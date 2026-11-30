"""서명 칸 나누기 작업(interpretation.signatures). 가짜 모델만 쓴다."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage

from mailmgr.app.assembly import open_store
from mailmgr.app.build.worker import PIPELINE, WAVE_PIPELINE
from mailmgr.core.contacts import SignatureFields, signature_hash
from mailmgr.core.jobs import JobRunner, JobState
from mailmgr.core.llm import LlmGateway, MemoryCredentialStore
from mailmgr.core.store import Store
from mailmgr.features.interpretation.domain.signatures import parse_signature_reply
from mailmgr.features.interpretation.domain.window import InterpretationWindow
from mailmgr.features.interpretation.signatures import SIGNATURE_STAGE, SIGNATURES, SignaturesJob

SIG = "팀장 / 볼트모빌리티㈜ | 파워트레인개발실 PE팀"
REPLY = json.dumps(
    {"org": "볼트모빌리티㈜", "dept": "파워트레인개발실 PE팀", "title": "팀장"}, ensure_ascii=False
)


class Clock:
    now = datetime(2026, 11, 9, 3)

    def __call__(self) -> datetime:
        return self.now


class Models:
    def __init__(self, replies: list[str]) -> None:
        self.replies = replies
        self.inputs: list[dict[str, Any]] = []

    def __call__(self, ep: Any, st: Any, key: Any) -> GenericFakeChatModel:
        owner = self

        class Model(GenericFakeChatModel):
            def invoke(self, input: Any, *args: Any, **kwargs: Any) -> AIMessage:
                assert st.stage == SIGNATURE_STAGE
                owner.inputs.append(json.loads(input[-1].content))
                return AIMessage(owner.replies.pop(0) if owner.replies else "{}")

        return Model(messages=iter([]))


def _add_mail(store: Store, mid: int, address: str, name: str) -> None:
    with store.batch() as conn:
        conn.execute(
            "INSERT INTO mail(id,subject,sender_name,sender_address,sent_at,created_at)"
            " VALUES (?,?,?,?,'2026-09-01T00:00:00Z','2026-09-01')",
            (mid, f"제목 {mid}", name, address),
        )
        conn.execute(
            "INSERT OR IGNORE INTO contact(address,names) VALUES (?,?)", (address, json.dumps([name]))
        )
        conn.execute(
            "INSERT INTO contact_signature(address,sig_hash,signature,last_at,mail_id)"
            " VALUES (?,?,?,'2026-09-01T00:00:00Z',?)",
            (address, signature_hash(SIG), SIG, mid),
        )


def _runner(store: Store, models: Models | None, clock: Clock | None = None) -> JobRunner:
    gateway = LlmGateway(MemoryCredentialStore(), store.data_dir / "logs", models) if models else None
    job = SignaturesJob(gateway, window=InterpretationWindow(), clock=clock or Clock())
    return JobRunner(store, {SIGNATURES: job})


def _fields(store: Store) -> list[tuple[str, str, str, str, str, str]]:
    return [
        tuple(r)
        for r in store.writer.execute("SELECT sig_hash,org,dept,title,method,status FROM signature_fields")
    ]


def test_each_signature_hash_is_split_once(tmp_path: Path) -> None:
    store = open_store(tmp_path)
    try:
        _add_mail(store, 1, "lee@x.example", "이수연")
        _add_mail(store, 2, "kim@x.example", "김")
        models = Models([REPLY])
        runner = _runner(store, models)
        assert runner.run(runner.submit(SIGNATURES)) == JobState.DONE
        assert _fields(store) == [
            (signature_hash(SIG), "볼트모빌리티㈜", "파워트레인개발실 PE팀", "팀장", "llm", "done")
        ]
        assert models.inputs == [{"name": "이수연", "signature": SIG}]
        assert runner.run(runner.submit(SIGNATURES)) == JobState.DONE
        assert len(models.inputs) == 1
    finally:
        store.close()


def test_failed_reply_keeps_rule_values_and_retry_replaces_them(tmp_path: Path) -> None:
    store = open_store(tmp_path)
    try:
        _add_mail(store, 1, "lee@x.example", "이수연")
        runner = _runner(store, Models(["형식 아님"] * 5))
        assert runner.run(runner.submit(SIGNATURES)) == JobState.DONE
        assert _fields(store) == [
            (signature_hash(SIG), "볼트모빌리티㈜", "파워트레인개발실 PE팀", "팀장", "rule", "failed")
        ]
        runner = _runner(store, Models([REPLY.replace("팀장", "PE팀장")]))
        assert runner.run(runner.submit(SIGNATURES, {"retry_failed": True})) == JobState.DONE
        assert _fields(store)[0][3:] == ("PE팀장", "llm", "done")
    finally:
        store.close()


def test_without_gateway_rule_values_are_saved_as_done(tmp_path: Path) -> None:
    store = open_store(tmp_path)
    try:
        _add_mail(store, 1, "lee@x.example", "이수연")
        runner = _runner(store, None)
        assert runner.run(runner.submit(SIGNATURES)) == JobState.DONE
        assert _fields(store)[0][4:] == ("rule", "done")
    finally:
        store.close()


def test_outside_window_defers_without_calls(tmp_path: Path) -> None:
    store = open_store(tmp_path)
    try:
        _add_mail(store, 1, "lee@x.example", "이수연")
        clock = Clock()
        clock.now = datetime(2026, 11, 9, 12)
        models = Models([REPLY])
        runner = _runner(store, models, clock)
        jid = runner.submit(SIGNATURES)
        assert runner.run(jid) == JobState.DONE
        assert models.inputs == [] and _fields(store) == []
        cursor = store.writer.execute("SELECT cursor FROM job_checkpoint WHERE job_id=?", (jid,)).fetchone()
        assert json.loads(cursor[0])["deferred"] is True
    finally:
        store.close()


def test_parse_signature_reply_rejects_extra_keys_and_long_values() -> None:
    assert parse_signature_reply('{"org": null, "dept": "PE팀"}') == SignatureFields("", "PE팀", "")
    with pytest.raises(ValueError):
        parse_signature_reply('{"org": "A", "phone": "010"}')
    with pytest.raises(ValueError):
        parse_signature_reply(json.dumps({"dept": "가" * 61}))
    with pytest.raises(ValueError):
        parse_signature_reply("[]")


def test_pipeline_runs_signatures_after_recent_and_not_in_waves() -> None:
    assert PIPELINE[PIPELINE.index("interpretation.recent") + 1] == SIGNATURES
    assert SIGNATURES not in WAVE_PIPELINE


def test_ignore_window_runs_outside_window(tmp_path: Path) -> None:
    store = open_store(tmp_path)
    try:
        _add_mail(store, 1, "lee@x.example", "이수연")
        clock = Clock()
        clock.now = datetime(2026, 11, 9, 12)
        models = Models([REPLY])
        runner = _runner(store, models, clock)
        assert runner.run(runner.submit(SIGNATURES, {"ignore_window": True})) == JobState.DONE
        assert models.inputs != [] and _fields(store) != []
    finally:
        store.close()
