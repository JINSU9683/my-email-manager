"""실제 해석 작업이 로컬 모델에 보내는 입력과 업그레이드 뒤의 증분 선택."""

import json
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, BaseMessage

from mailmgr.app.assembly import MIGRATIONS
from mailmgr.core.config import default_config_store
from mailmgr.core.jobs import JobRunner, JobState
from mailmgr.core.llm import Endpoint, LlmGateway, MemoryCredentialStore, StageConfig, load_stage, save_stage
from mailmgr.core.store import Store
from mailmgr.features.interpretation.service import FILES, MAILS, FilesJob, MailsJob, mail_input


class Models:
    def __init__(self) -> None:
        self.sent: list[tuple[Endpoint, StageConfig, list[BaseMessage]]] = []

    def __call__(self, ep: Endpoint, st: StageConfig, key: str | None) -> GenericFakeChatModel:
        owner = self

        class Model(GenericFakeChatModel):
            def invoke(self, input: Any, *args: Any, **kwargs: Any) -> AIMessage:
                owner.sent.append((ep, st, list(input)))
                if st.stage == "attachment_description":
                    return AIMessage("문서 설명")
                payload = json.loads(str(input[-1].content))
                relations = [{"id": f["id"], "relation": "검토 자료"} for f in payload["files"]]
                return AIMessage(
                    json.dumps({"summary": "메일 요약", "relations": relations}, ensure_ascii=False)
                )

        return Model(messages=iter([]))


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    store = Store(tmp_path / "data")
    store.migrate(MIGRATIONS)
    digest = store.blobs.put(b"document")
    with store.batch() as c:
        c.execute("INSERT INTO mail(id,subject,created_at) VALUES(1,'검토 요청','2026-11-17')")
        c.execute(
            "INSERT INTO mail_body(mail_id,body_source,new_body_md,normalizer_version) VALUES(1,'plain',?,1)",
            ("메일 본문 " * 4000,),
        )
        c.execute(
            "INSERT INTO attachment(mail_id,ordinal,filename,blob_hash,method)"
            " VALUES(1,0,'보고서.txt',?,'file')",
            (digest,),
        )
        c.execute(
            "INSERT INTO attachment_text(blob_hash,status,text_md,extractor,extractor_version,created_at)"
            " VALUES(?,'done',?,'test',1,'2026-11-17')",
            (digest, "문서 내용 " * 4000),
        )
    yield store
    store.close()


def runner(store: Store, models: Models) -> JobRunner:
    gateway = LlmGateway(MemoryCredentialStore(), models)
    return JobRunner(
        store,
        {
            FILES: FilesJob(store.blobs, lambda c, mid: "indexed", gateway),
            MAILS: MailsJob(store.data_dir / "okf", lambda c, mid: "indexed", gateway),
        },
    )


@pytest.mark.parametrize("num_ctx", [8192, 16384])
@pytest.mark.parametrize("stage", ["attachment_description", "mail_interpretation"])
def test_local_input_never_exceeds_stage_budget(store: Store, num_ctx: int, stage: str) -> None:
    config = default_config_store()
    for name in ("attachment_description", "mail_interpretation"):
        # 사용자가 고른 8192 문맥도 기본값 마이그레이션과 독립적으로 확인한다.
        save_stage(config, replace(load_stage(config, name), num_ctx=num_ctx, thinking=False))
    models = Models()
    jobs = runner(store, models)
    for kind in (FILES, MAILS):
        assert jobs.run(jobs.submit(kind)) == JobState.DONE
    assert [st.stage for _, st, _ in models.sent] == ["attachment_description", "mail_interpretation"]
    for ep, st, messages in models.sent:
        if st.stage != stage:
            continue
        assert ep.name == "ollama" and ep.base_url == "http://127.0.0.1:11434"
        # 실제 모델 경계의 시스템+사용자 메시지 전체와 출력 예약분을 함께 센다.
        assert sum(len(str(m.content)) for m in messages) * 1.5 + st.max_tokens <= st.num_ctx
        if st.stage == "attachment_description":
            assert len(str(messages[-1].content)) < 12000
        else:
            assert len(json.loads(str(messages[-1].content))["body"]) <= 6000


def test_already_interpreted_files_not_reinterpreted_after_upgrade(store: Store) -> None:
    c = store.writer
    digest = c.execute("SELECT blob_hash FROM attachment").fetchone()[0]
    c.execute(
        "INSERT INTO attachment_interpretation(blob_hash,status,description,model,created_at)"
        " VALUES(?,'done','기존 설명','gemma4:e4b','2026-11-17')",
        (digest,),
    )
    value = mail_input(c, 1, "indexed")
    assert value is not None
    c.execute(
        "INSERT INTO mail_interpretation(mail_id,status,summary,summary_method,input_hash)"
        " VALUES(1,'done','기존 요약','llm',?)",
        (value.input_hash,),
    )
    config = default_config_store()
    config.set(
        "llm.stages.attachment_description",
        dict(endpoint="ollama", model="gemma4:e4b", max_tokens=2048, num_ctx=8192),
    )
    assert load_stage(config, "attachment_description").num_ctx == 16384
    before = tuple(c.execute("SELECT * FROM attachment_interpretation").fetchone())
    models = Models()
    jobs = runner(store, models)
    for kind in (FILES, MAILS):
        assert jobs.run(jobs.submit(kind)) == JobState.DONE
    assert models.sent == []
    assert tuple(c.execute("SELECT * FROM attachment_interpretation").fetchone()) == before
    got = c.execute("SELECT summary,input_hash FROM mail_interpretation").fetchone()
    assert tuple(got) == ("기존 요약", value.input_hash)
    assert c.execute("SELECT count(*) FROM ai_run").fetchone()[0] == 0


def test_local_reply_input_never_exceeds_stage_budget(store: Store) -> None:
    with store.batch() as c:
        c.execute(
            "INSERT INTO mail(id,subject,sender_name,created_at) VALUES(2,'원본 요청','김가상','2026-11-16')"
        )
        c.execute(
            "INSERT INTO mail_body(mail_id,body_source,new_body_md,normalizer_version) VALUES(2,'plain',?,1)",
            ("부모 본문 " * 600,),
        )
        c.execute("INSERT INTO thread(id) VALUES(1)")
        c.execute("INSERT INTO thread_member VALUES(2,1,NULL,'root',0)")
        c.execute("INSERT INTO thread_member VALUES(1,1,2,'in_reply_to',1)")
    config = default_config_store()
    for name in ("attachment_description", "mail_interpretation"):
        save_stage(config, replace(load_stage(config, name), num_ctx=8192, thinking=False))
    models = Models()
    jobs = runner(store, models)
    for kind in (FILES, MAILS):
        assert jobs.run(jobs.submit(kind)) == JobState.DONE
    mail_calls = [(st, msgs) for _, st, msgs in models.sent if st.stage == "mail_interpretation"]
    assert len(mail_calls) == 2
    for st, messages in mail_calls:
        assert sum(len(str(m.content)) for m in messages) * 1.5 + st.max_tokens <= st.num_ctx
    replied = [
        json.loads(str(msgs[-1].content)) for _, msgs in mail_calls if "reply_to" in str(msgs[-1].content)
    ]
    assert len(replied) == 1 and replied[0]["reply_to"]["sender"] == "김가상"
