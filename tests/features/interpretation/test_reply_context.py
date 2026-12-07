"""회신 대상을 참고한 메일 요약 규칙과 입력 조립 시험."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from features.interpretation.test_interpretation import FakeModels
from mailmgr.app.assembly import MIGRATIONS
from mailmgr.core.jobs import JobRunner, JobState
from mailmgr.core.llm import LlmGateway, MemoryCredentialStore
from mailmgr.core.store import Store
from mailmgr.features.interpretation.domain.rules import (
    MAIL_SUMMARY_MAX_CHARS,
    REPLY_BODY_CHARS,
    ReplyContext,
    clip_words,
    fit_mail_message,
    parse_mail_reply,
    summary_rule,
)
from mailmgr.features.interpretation.mailbox import mailbox_summary
from mailmgr.features.interpretation.service import MAILS, MailsJob, mail_input, reply_context


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    st = Store(tmp_path)
    st.migrate(MIGRATIONS)
    try:
        yield st
    finally:
        st.close()


def _add_mail(
    store: Store,
    mid: int,
    *,
    subject: str = "안건",
    sender_name: str | None = None,
    body: str = "",
    signature: str = "",
    is_restored: int = 0,
) -> None:
    with store.batch() as c:
        c.execute(
            "INSERT INTO mail(id, subject, sender_name, is_restored, created_at)"
            " VALUES (?, ?, ?, ?, '2026-01-01T00:00:00Z')",
            (mid, subject, sender_name, is_restored),
        )
        c.execute(
            "INSERT INTO mail_body(mail_id, body_source, new_body_md, signature_md, normalizer_version)"
            " VALUES (?, 'plain', ?, ?, 2)",
            (mid, body, signature),
        )


def test_short_reply_goes_to_model() -> None:
    assert summary_rule("네, 그렇게 진행하겠습니다.", "indexed", has_reply=True) == ("llm", "")
    assert summary_rule("네, 그렇게 진행하겠습니다.", "indexed") == ("body", "네, 그렇게 진행하겠습니다.")
    assert summary_rule("짧은 기록", "record_only", has_reply=True) == ("record_only", "짧은 기록")


def test_clip_words_cuts_at_word_boundary() -> None:
    assert REPLY_BODY_CHARS == 1500
    assert clip_words("가나 다라 마바", 100) == "가나 다라 마바"
    out = clip_words("가나다 " * 600, 1500)
    assert len(out) <= 1500 and out.endswith("…") and not out[:-1].endswith(" ")


def test_reply_payload_excludes_mail_id() -> None:
    ctx = ReplyContext("parent", 7, "김가상", "검토 요청", ("표.xlsx",))
    assert ctx.payload() == {
        "source": "parent",
        "sender": "김가상",
        "body": "검토 요청",
        "attachments": ["표.xlsx"],
    }


def test_parent_context_uses_sender_name_body_and_attachment_names(store: Store) -> None:
    img_hash = "b" * 64
    logo_hash = "c" * 64
    inline_hash = "d" * 64
    _add_mail(
        store,
        1,
        subject="견적 검토 요청",
        sender_name="김가상",
        body=f"견적 검토 부탁드립니다.\n![표](img:{img_hash})\n\n서명줄",
        signature="서명줄",
    )
    _add_mail(store, 2, subject="Re: 견적 검토 요청", sender_name="이가상", body="확인했습니다.")
    with store.batch() as c:
        c.execute("INSERT INTO thread(id) VALUES (10)")
        c.execute(
            "INSERT INTO thread_member(mail_id, thread_id, parent_mail_id, link_basis)"
            " VALUES (1, 10, NULL, 'root')"
        )
        c.execute(
            "INSERT INTO thread_member(mail_id, thread_id, parent_mail_id, link_basis)"
            " VALUES (2, 10, 1, 'in_reply_to')"
        )
        c.execute(
            "INSERT INTO attachment(mail_id, ordinal, filename, blob_hash, method, is_inline)"
            " VALUES (1, 0, '견적.xlsx', 'e', 'file', 0)"
        )
        c.execute(
            "INSERT INTO attachment(mail_id, ordinal, filename, blob_hash, method, is_inline)"
            " VALUES (1, 1, '로고.png', ?, 'file', 0)",
            (logo_hash,),
        )
        c.execute("INSERT INTO image(blob_hash, status, is_decorative) VALUES (?, 'ok', 1)", (logo_hash,))
        c.execute(
            "INSERT INTO attachment(mail_id, ordinal, filename, content_id, blob_hash, method, is_inline)"
            " VALUES (1, 2, '본문그림.png', 'cid1', ?, 'file', 0)",
            (inline_hash,),
        )
        c.execute(
            "INSERT INTO body_image(mail_id, seq, blob_hash, origin) VALUES (1, 0, ?, 'cid')", (inline_hash,)
        )
    ctx = reply_context(store.writer, 2)
    assert ctx is not None
    assert ctx.source == "parent" and ctx.mail_id == 1 and ctx.sender == "김가상"
    assert "서명줄" not in ctx.body and "img:" not in ctx.body
    assert "견적 검토 부탁드립니다." in ctx.body
    assert ctx.attachments == ("견적.xlsx",)


def test_parent_body_clipped_to_1500(store: Store) -> None:
    _add_mail(store, 1, sender_name="김가상", body="가나다라 " * 600)
    _add_mail(store, 2, sender_name="이가상", body="확인했습니다.")
    with store.batch() as c:
        c.execute("INSERT INTO thread(id) VALUES (10)")
        c.execute("INSERT INTO thread_member VALUES (1, 10, NULL, 'root', 0)")
        c.execute("INSERT INTO thread_member VALUES (2, 10, 1, 'in_reply_to', 1)")
    ctx = reply_context(store.writer, 2)
    assert ctx is not None
    assert len(ctx.body) <= 1500 and ctx.body.endswith("…")


def test_quote_fallback_when_no_parent(store: Store) -> None:
    _add_mail(store, 5, sender_name="박가상", body="", is_restored=1)
    _add_mail(store, 2, sender_name="이가상", body="승인합니다.")
    with store.batch() as c:
        c.execute(
            "INSERT INTO body_block(mail_id, seq, kind, text_md, quoted_mail_id)"
            " VALUES (2, 1, 'quote', '일정 조정 검토 부탁드립니다.', 5)"
        )
    ctx = reply_context(store.writer, 2)
    assert ctx is not None
    assert ctx.source == "quote" and ctx.mail_id is None and ctx.sender == "박가상"
    assert ctx.body == "일정 조정 검토 부탁드립니다." and ctx.attachments == ()


def test_quote_fallback_without_link_has_no_sender(store: Store) -> None:
    _add_mail(store, 2, sender_name="이가상", body="승인합니다.")
    with store.batch() as c:
        c.execute(
            "INSERT INTO body_block(mail_id, seq, kind, text_md, quoted_mail_id)"
            " VALUES (2, 1, 'quote', '초안 검토 바랍니다.', NULL)"
        )
    ctx = reply_context(store.writer, 2)
    assert ctx is not None
    assert ctx.source == "quote" and ctx.mail_id is None and ctx.sender is None
    assert ctx.body == "초안 검토 바랍니다."


def test_empty_parent_body_falls_back_to_quote(store: Store) -> None:
    _add_mail(store, 1, sender_name="김가상", body="서명만 있음", signature="서명만 있음")
    _add_mail(store, 2, sender_name="이가상", body="확인했습니다.")
    with store.batch() as c:
        c.execute("INSERT INTO thread(id) VALUES (10)")
        c.execute("INSERT INTO thread_member VALUES (1, 10, NULL, 'root', 0)")
        c.execute("INSERT INTO thread_member VALUES (2, 10, 1, 'in_reply_to', 1)")
        c.execute(
            "INSERT INTO body_block(mail_id, seq, kind, text_md, quoted_mail_id)"
            " VALUES (2, 1, 'quote', '인용된 원문 내용', NULL)"
        )
    ctx = reply_context(store.writer, 2)
    assert ctx is not None
    assert ctx.source == "quote" and ctx.body == "인용된 원문 내용"


def test_no_reply_keeps_old_fingerprint(store: Store) -> None:
    _add_mail(store, 1, subject="공지", sender_name="김가상", body="단독 메일 본문")
    value = mail_input(store.writer, 1, "indexed")
    assert value is not None
    old_payload = {
        "state": "indexed",
        "subject": "공지",
        "body": "단독 메일 본문",
        "files": [],
        "readings": [],
    }
    expected = hashlib.sha256(
        json.dumps(old_payload, ensure_ascii=False, sort_keys=True).encode()
    ).hexdigest()
    assert value.input_hash == expected and value.reply is None


def test_new_parent_link_changes_fingerprint_and_mailbox_pending(store: Store) -> None:
    _add_mail(store, 1, subject="요청", sender_name="김가상", body="자료 검토 요청드립니다.")
    _add_mail(store, 2, subject="Re: 요청", sender_name="이가상", body="확인했습니다.")
    before = mail_input(store.writer, 2, "indexed")
    assert before is not None
    with store.batch() as c:
        c.execute(
            "INSERT INTO mail_interpretation(mail_id, status, summary, summary_method, input_hash)"
            " VALUES (2, 'done', '확인했습니다.', 'body', ?)",
            (before.input_hash,),
        )
    assert mailbox_summary(store.writer, 2, "indexed", False) == ("확인했습니다.", False)
    with store.batch() as c:
        c.execute("INSERT INTO thread(id) VALUES (10)")
        c.execute("INSERT INTO thread_member VALUES (1, 10, NULL, 'root', 0)")
        c.execute("INSERT INTO thread_member VALUES (2, 10, 1, 'in_reply_to', 1)")
    after = mail_input(store.writer, 2, "indexed")
    assert after is not None and after.input_hash != before.input_hash
    assert mailbox_summary(store.writer, 2, "indexed", False)[1] is True


def test_short_reply_rule_is_llm(store: Store) -> None:
    _add_mail(store, 1, sender_name="김가상", body="안건 검토 바랍니다.")
    _add_mail(store, 2, sender_name="이가상", body="확인했습니다.")
    with store.batch() as c:
        c.execute("INSERT INTO thread(id) VALUES (10)")
        c.execute("INSERT INTO thread_member VALUES (1, 10, NULL, 'root', 0)")
        c.execute("INSERT INTO thread_member VALUES (2, 10, 1, 'in_reply_to', 1)")
    value = mail_input(store.writer, 2, "indexed")
    assert value is not None
    assert value.rule() == ("llm", "")


def test_reply_to_sent_to_model_for_short_reply(store: Store) -> None:
    _add_mail(store, 1, subject="견적 검토", sender_name="김가상", body="견적서 검토 부탁드립니다.")
    _add_mail(store, 2, subject="Re: 견적 검토", sender_name="이가상", body="확인했습니다.")
    with store.batch() as c:
        c.execute("INSERT INTO thread(id) VALUES (10)")
        c.execute("INSERT INTO thread_member VALUES (1, 10, NULL, 'root', 0)")
        c.execute("INSERT INTO thread_member VALUES (2, 10, 1, 'in_reply_to', 1)")
    fake = FakeModels()
    gw = LlmGateway(MemoryCredentialStore(), fake)
    runner = JobRunner(store, {MAILS: MailsJob(store.data_dir / "okf", lambda _c, _m: "indexed", gw)})
    assert runner.run(runner.submit(MAILS)) == JobState.DONE
    assert len(fake.mail_inputs) == 1
    assert fake.mail_inputs[-1]["reply_to"]["sender"] == "김가상"
    assert fake.mail_inputs[-1]["reply_to"]["body"] == "견적서 검토 부탁드립니다."
    row = store.writer.execute("SELECT summary_method FROM mail_interpretation WHERE mail_id = 2").fetchone()
    assert row is not None and row[0] == "llm"


def test_no_reply_to_key_without_context(store: Store) -> None:
    _add_mail(store, 1, subject="공지", sender_name="김가상", body="긴 공지 본문 " * 40)
    fake = FakeModels()
    gw = LlmGateway(MemoryCredentialStore(), fake)
    runner = JobRunner(store, {MAILS: MailsJob(store.data_dir / "okf", lambda _c, _m: "indexed", gw)})
    assert runner.run(runner.submit(MAILS)) == JobState.DONE
    assert len(fake.mail_inputs) == 1
    assert "reply_to" not in fake.mail_inputs[-1]


def test_budget_shrinks_reply_before_body() -> None:
    reply = {
        "source": "parent",
        "sender": "김가상",
        "body": "앞 " * 750,
        "attachments": ["표.xlsx"],
    }
    out = fit_mail_message({"title": "t", "files": []}, "본" * 3000, reply, limit=3800)
    assert out["body"] == "본" * 3000
    assert 0 < len(out["reply_to"]["body"]) < 1500
    assert out["reply_to"]["body"].endswith("…")
    assert len(json.dumps(out, ensure_ascii=False)) <= 3800


def test_budget_drops_reply_body_when_little_room() -> None:
    reply = {
        "source": "parent",
        "sender": "김가상",
        "body": "앞 " * 750,
        "attachments": ["표.xlsx"],
    }
    out = fit_mail_message({"title": "t", "files": []}, "본" * 3000, reply, limit=3200)
    assert out["body"] == "본" * 3000
    assert out["reply_to"]["body"] == ""
    assert out["reply_to"]["sender"] == "김가상"
    assert out["reply_to"]["attachments"] == ["표.xlsx"]


def test_without_gateway_short_reply_waits_and_plain_short_mail_saved(store: Store) -> None:
    _add_mail(store, 1, subject="요청", sender_name="김가상", body="검토 요청합니다.")
    _add_mail(store, 2, subject="Re: 요청", sender_name="이가상", body="확인했습니다.")
    with store.batch() as c:
        c.execute("INSERT INTO thread(id) VALUES (10)")
        c.execute("INSERT INTO thread_member VALUES (1, 10, NULL, 'root', 0)")
        c.execute("INSERT INTO thread_member VALUES (2, 10, 1, 'in_reply_to', 1)")
    runner = JobRunner(store, {MAILS: MailsJob(store.data_dir / "okf", lambda _c, _m: "indexed", None)})
    assert runner.run(runner.submit(MAILS)) == JobState.DONE
    rows = {
        int(r[0]): r[1]
        for r in store.writer.execute("SELECT mail_id, summary_method FROM mail_interpretation").fetchall()
    }
    assert rows == {1: "body"}


def test_saved_summary_records_context_mail_id(store: Store) -> None:
    _add_mail(store, 1, subject="원본", sender_name="김가상", body="검토 요청드립니다.")
    _add_mail(store, 2, subject="Re: 원본", sender_name="이가상", body="확인했습니다.")
    _add_mail(store, 3, subject="Re: 인용만", sender_name="박가상", body="동의합니다.")
    with store.batch() as c:
        c.execute("INSERT INTO thread(id) VALUES (10)")
        c.execute("INSERT INTO thread_member VALUES (1, 10, NULL, 'root', 0)")
        c.execute("INSERT INTO thread_member VALUES (2, 10, 1, 'in_reply_to', 1)")
        c.execute(
            "INSERT INTO body_block(mail_id, seq, kind, text_md, quoted_mail_id)"
            " VALUES (3, 1, 'quote', '인용 원문 내용입니다.', NULL)"
        )
    fake = FakeModels()
    gw = LlmGateway(MemoryCredentialStore(), fake)
    runner = JobRunner(store, {MAILS: MailsJob(store.data_dir / "okf", lambda _c, _m: "indexed", gw)})
    assert runner.run(runner.submit(MAILS)) == JobState.DONE
    rows = {
        int(r[0]): r[1]
        for r in store.writer.execute("SELECT mail_id, context_mail_id FROM mail_interpretation").fetchall()
    }
    assert rows == {1: None, 2: 1, 3: None}


def test_parse_mail_reply_limit_is_150() -> None:
    assert MAIL_SUMMARY_MAX_CHARS == 150
    s150 = "가" * 150
    assert parse_mail_reply(json.dumps({"summary": s150, "relations": []}), set()).summary == s150
    with pytest.raises(ValueError, match="150"):
        parse_mail_reply(json.dumps({"summary": "가" * 151, "relations": []}), set())


def test_130_char_summary_saved_on_first_try_and_151_char_retried(store: Store) -> None:
    from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
    from langchain_core.messages import AIMessage

    from mailmgr.app.assembly import viewer_services

    s130 = "요약내용" * 32 + "끝!"  # 130자
    s151 = "가" * 151
    s120 = "수정요약" * 30  # 120자
    assert len(s130) == 130 and len(s151) == 151 and len(s120) == 120

    _add_mail(store, 1, subject="안건1", sender_name="김가상", body="긴 본문 " * 40)
    _add_mail(store, 2, subject="안건2", sender_name="이가상", body="긴 본문 " * 40)

    responses = iter(
        [
            json.dumps({"summary": s130, "relations": []}, ensure_ascii=False),
            json.dumps({"summary": s151, "relations": []}, ensure_ascii=False),
            json.dumps({"summary": s120, "relations": []}, ensure_ascii=False),
        ]
    )
    calls: list[int] = []

    def models(ep: object, st: object, key: object) -> GenericFakeChatModel:
        class Model(GenericFakeChatModel):
            def invoke(self, input: object, *args: object, **kwargs: object) -> AIMessage:
                calls.append(1)
                return AIMessage(next(responses))

        return Model(messages=iter([]))

    gw = LlmGateway(MemoryCredentialStore(), models)
    runner = JobRunner(store, {MAILS: MailsJob(store.data_dir / "okf", lambda _c, _m: "indexed", gw)})
    assert runner.run(runner.submit(MAILS)) == JobState.DONE
    assert len(calls) == 3  # 메일 1은 1회(130자), 메일 2는 2회(151자 거부 -> 120자)
    saved = {
        int(r[0]): r[1]
        for r in store.writer.execute("SELECT mail_id, summary FROM mail_interpretation").fetchall()
    }
    assert saved == {1: s130, 2: s120}
    assert mailbox_summary(store.writer, 1, "indexed", False)[0] == s130
    viewer, _, close = viewer_services(store)
    try:
        assert viewer.summary is not None and viewer.summary(1) == s130
    finally:
        close()


def test_reply_mail_thinks_on_first_call_while_plain_mail_keeps_thinking_off(store: Store) -> None:
    from dataclasses import replace

    from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
    from langchain_core.messages import AIMessage

    from mailmgr.core.llm import Endpoint, EndpointKind, StageConfig, load_stage, save_endpoint, save_stage
    from mailmgr.core.llm.gateway import THINKING_RETRY_TOKENS

    save_endpoint(
        store.config, Endpoint("nvidia", EndpointKind.OPENAI, "https://integrate.api.nvidia.com/v1")
    )
    save_stage(
        store.config,
        replace(
            load_stage(store.config, "mail_interpretation"),
            endpoint="nvidia",
            model="nemotron",
            thinking=False,
            max_tokens=2048,
            num_ctx=16384,
        ),
    )
    _add_mail(store, 1, subject="원본 안건", sender_name="김가상", body="긴 원본 본문 " * 40)
    _add_mail(store, 2, subject="Re: 원본 안건", sender_name="이가상", body="회신 본문 " * 200)
    with store.batch() as c:
        c.execute("INSERT INTO thread(id) VALUES (10)")
        c.execute("INSERT INTO thread_member VALUES (1, 10, NULL, 'root', 0)")
        c.execute("INSERT INTO thread_member VALUES (2, 10, 1, 'in_reply_to', 1)")

    sent: list[tuple[StageConfig, dict[str, object]]] = []

    def models(ep: object, st: StageConfig, key: object) -> GenericFakeChatModel:
        class Model(GenericFakeChatModel):
            def invoke(self, input: Any, *args: Any, **kwargs: Any) -> AIMessage:
                payload = json.loads(str(input[-1].content))
                sent.append((st, payload))
                return AIMessage('{"summary":"요약 완료","relations":[]}')

        return Model(messages=iter([]))

    gw = LlmGateway(MemoryCredentialStore(), models, config=store.config)
    runner = JobRunner(store, {MAILS: MailsJob(store.data_dir / "okf", lambda _c, _m: "indexed", gw)})
    assert runner.run(runner.submit(MAILS)) == JobState.DONE
    assert len(sent) == 2
    plain_st, plain_payload = sent[0]
    reply_st, reply_payload = sent[1]
    assert "reply_to" not in plain_payload
    assert "reply_to" in reply_payload
    # 생각 모드 출력 한도 가산(+12,288)이 입력 예산을 500자로 줄이지 않는다.
    assert len(str(reply_payload["body"])) == len(("회신 본문 " * 200).strip())
    assert (plain_st.thinking, plain_st.max_tokens) == (False, 2048)
    assert (reply_st.thinking, reply_st.max_tokens) == (True, 2048 + THINKING_RETRY_TOKENS)
    run_params = [
        json.loads(r[0]) for r in store.writer.execute("SELECT params FROM ai_run ORDER BY id").fetchall()
    ]
    assert [(p["thinking"], p["max_tokens"]) for p in run_params] == [
        (False, 2048),
        (True, 2048 + THINKING_RETRY_TOKENS),
    ]
