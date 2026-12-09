from __future__ import annotations

import io
import json
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage
from PIL import Image

from mailmgr.app.assembly import open_store
from mailmgr.app.config import Settings
from mailmgr.app.server import create_app
from mailmgr.core.jobs import BatchContext, BatchResult, JobRunner, JobState
from mailmgr.core.llm import LlmGateway, MemoryCredentialStore
from mailmgr.core.store import now_utc
from mailmgr.features.interpretation.service import FILES, MAILS, FilesJob, MailsJob


def test_file_retry_resolves_failures_and_leaves_successful_files_untouched(tmp_path: Path) -> None:
    store = open_store(tmp_path)
    stream = io.BytesIO()
    Image.new("RGB", (100, 100), "blue").save(stream, format="PNG")
    blob = store.blobs.put(stream.getvalue())
    with store.batch() as conn:
        conn.execute("INSERT INTO mail(subject,created_at) VALUES ('그림',?)", (now_utc(),))
        conn.execute("INSERT INTO body_image(mail_id,seq,blob_hash,origin) VALUES (1,0,?,'cid')", (blob,))
        conn.execute("INSERT INTO image VALUES (?,'ok',100,100,0)", (blob,))
    replies = iter([AIMessage("no image")] * 3 + [AIMessage("그림 속 글자\n설명: 파란 그림")])
    model = GenericFakeChatModel(messages=replies)
    gw = LlmGateway(MemoryCredentialStore(), lambda *_: model)
    job = FilesJob(store.blobs, lambda *_: "indexed", gw)
    runner = JobRunner(store, {FILES: job})
    assert runner.run(runner.submit(FILES)) == JobState.DONE
    assert store.writer.execute("SELECT status FROM image_text").fetchone()[0] == "refused"
    assert store.writer.execute("SELECT COUNT(*) FROM job_failure WHERE resolved=0").fetchone()[0] == 1
    assert runner.run(runner.submit(FILES, {"retry_failed": True})) == JobState.DONE
    assert store.writer.execute("SELECT status FROM image_text").fetchone()[0] == "done"
    assert store.writer.execute("SELECT COUNT(*) FROM job_failure WHERE resolved=0").fetchone()[0] == 0
    runs = store.writer.execute("SELECT COUNT(*) FROM ai_run").fetchone()[0]
    assert runner.run(runner.submit(FILES, {"retry_failed": True})) == JobState.DONE
    assert store.writer.execute("SELECT COUNT(*) FROM ai_run").fetchone()[0] == runs == 4
    store.close()


def test_mail_retry_failed_again_terminates_and_can_later_succeed(tmp_path: Path) -> None:
    store = open_store(tmp_path)
    with store.batch() as conn:
        conn.execute("INSERT INTO mail(subject,created_at) VALUES ('긴 메일',?)", (now_utc(),))
        conn.execute(
            "INSERT INTO mail_body(mail_id,body_source,new_body_md,normalizer_version)"
            " VALUES (1,'plain',?,1)",
            ("업무 자료 " * 50,),
        )
    replies = iter([AIMessage("invalid")] * 6 + [AIMessage('{"summary":"요약","relations":[]}')])
    model = GenericFakeChatModel(messages=replies)
    gw = LlmGateway(MemoryCredentialStore(), lambda *_: model)
    runner = JobRunner(store, {MAILS: MailsJob(tmp_path / "okf", lambda *_: "indexed", gw)})
    first = runner.submit(MAILS)
    assert runner.run(first) == JobState.DONE
    retry = runner.submit(MAILS, {"retry_failed": True})
    assert runner.run(retry) == JobState.DONE
    assert store.writer.execute("SELECT progress_done FROM job WHERE id=?", (retry,)).fetchone()[0] == 1
    assert store.writer.execute("SELECT status FROM mail_interpretation").fetchone()[0] == "failed"
    assert runner.run(runner.submit(MAILS, {"retry_failed": True})) == JobState.DONE
    assert (
        store.writer.execute("SELECT status,summary FROM mail_interpretation").fetchone()["summary"] == "요약"
    )
    assert store.writer.execute("SELECT COUNT(*) FROM job_failure WHERE resolved=0").fetchone()[0] == 0
    store.close()


def test_retrying_a_failed_wave_step_runs_only_failed_items(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """물결로 나눈 빌드(초기 구축·지금 동기화)의 실패 항목도 다시 시도할 수 있다. 재시도 단계는 원래 단계의
    물결 인자(`wave`·`wave_limit`·`mail_ids`)를 가져오지 않는다. 가져오면 재시도 빌드가 자기 종류의 물결
    크기를 찾다 `KeyError`로 시작하지 못했다(2026-12-09 v1.4.0 다시 가져오기, 메일 11 정규화 실패)."""
    from mailmgr.app import server
    from mailmgr.app.build.worker import PIPELINE, BuildWorker

    monkeypatch.setattr(server.SearchRuntime, "start_warmup", lambda self: None)
    seen: list[dict[str, object]] = []

    class Handler:
        def __init__(self, kind: str) -> None:
            self.kind = kind

        def run_batch(self, ctx: BatchContext, cursor: object) -> BatchResult:
            seen.append({"kind": self.kind, **ctx.params})
            return BatchResult(None, 1, True, 1)

    monkeypatch.setattr(
        server,
        "BuildWorker",
        lambda settings: BuildWorker(settings, factory=lambda *_: {kind: Handler(kind) for kind in PIPELINE}),
    )
    settings = Settings(data_dir=tmp_path / "data")
    store = open_store(settings.data_dir)
    wave = {"wave": 1, "wave_limit": 200, "mail_ids": [11, 20]}
    with store.batch() as conn:
        now = now_utc()
        conn.execute(
            "INSERT INTO build(id,kind,state,params,created_at,finished_at)"
            " VALUES (1,'initial','done',?,?,?)",
            (json.dumps({"wave_mail_ids": {"1": [11, 20]}}), now, now),
        )
        conn.execute(
            "INSERT INTO job(id,kind,params,state,created_at) VALUES (10,'ingestion.normalize',?,'done',?)",
            (json.dumps(wave), now),
        )
        conn.execute(
            "INSERT INTO build_step(build_id,seq,kind,params,job_id) VALUES (1,0,'ingestion.normalize',?,10)",
            (json.dumps(wave),),
        )
        conn.execute(
            "INSERT INTO job_failure(job_id,stage,item_ref,error,last_at)"
            " VALUES (10,'normalize','mail:11','x',?)",
            (now,),
        )
    store.close()
    with TestClient(create_app(settings), base_url="http://127.0.0.1:8765") as client:
        retry = client.post("/api/builds/1/retry", json={})
        assert retry.status_code == 200
        bid = retry.json()["id"]
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            state = next(b for b in client.get("/api/builds/current").json()["items"] if b["id"] == bid)[
                "state"
            ]
            if state in {"done", "failed"}:
                break
            time.sleep(0.01)
        assert state == "done"
    assert [s["kind"] for s in seen] == ["ingestion.normalize"]
    assert seen[0]["retry_failed"] is True and seen[0]["retry_job_id"] == 10
    assert not {"wave", "wave_limit", "mail_ids"} & set(seen[0])
