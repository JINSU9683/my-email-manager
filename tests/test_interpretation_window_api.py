from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from mailmgr.app.assembly import open_store
from mailmgr.app.build.worker import PIPELINE, BuildWorker, enqueue
from mailmgr.app.config import Settings
from mailmgr.app.server import create_app
from mailmgr.core.jobs import BatchContext, BatchResult


def test_window_settings_and_numeric_backlog(tmp_path: Path) -> None:
    settings = Settings(data_dir=tmp_path, web_dist=tmp_path / "no-web")
    with TestClient(create_app(settings), base_url="http://127.0.0.1:8765") as client:
        assert client.get("/api/settings/interpretation-window").json() == {"start": "02:00", "end": "07:00"}
        assert (
            client.post(
                "/api/settings/interpretation-window", json={"start": "22:00", "end": "05:00"}
            ).status_code
            == 200
        )
        assert client.get("/api/settings/interpretation-window").json() == {"start": "22:00", "end": "05:00"}
        assert client.get("/api/sources").json()["interpretation"]["estimated_days"] is None
        store = open_store(tmp_path)
        with store.batch() as c:
            c.execute("INSERT INTO mail(subject,created_at) VALUES ('비공개 제목','2026-11-09')")
            c.execute(
                "INSERT INTO mail_body(mail_id,body_source,new_body_md,normalizer_version)"
                " VALUES (1,'plain','비공개 본문',1)"
            )
            c.execute(
                "INSERT INTO triage_override(mail_id,state,created_at) VALUES (1,'indexed','2026-11-09')"
            )
            bid = c.execute(
                "INSERT INTO build(kind,state,created_at) VALUES ('nightly','done','2026-11-09')"
            ).lastrowid
            c.execute(
                "INSERT INTO build_step(build_id,seq,kind,params,result)"
                " VALUES (?,0,'interpretation.recent','{}',?)",
                (
                    bid,
                    json.dumps(
                        {
                            "processed_mails": 10,
                            "elapsed_seconds": 25200,
                            "remaining_mails": 1,
                            "deferred": True,
                        }
                    ),
                ),
            )
        store.close()
        result = client.get("/api/sources").json()["interpretation"]
        assert result["remaining_mails"] == 1
        assert result["estimated_days"] == 1
        assert result["seconds_per_mail"] == 2520
        assert "비공개" not in json.dumps(result, ensure_ascii=False)
        assert (
            client.post(
                "/api/settings/interpretation-window",
                json={"start": "22:00", "end": "05:00"},
                headers={"Host": "evil.test"},
            ).status_code
            == 400
        )
        assert (
            client.post(
                "/api/settings/interpretation-window",
                json={"start": "22:00", "end": "05:00"},
                headers={"Origin": "http://evil.test"},
            ).status_code
            == 403
        )


@pytest.mark.parametrize(
    "body",
    [
        {"start": "02:00", "end": "02:00"},
        {"start": "2:00", "end": "07:00"},
        {"start": "24:00", "end": "05:00"},
        {"start": "02:60", "end": "07:00"},
        {"start": None, "end": "07:00"},
        {"end": "07:00"},
    ],
)
def test_window_rejects_invalid_api_values(tmp_path: Path, body: object) -> None:
    settings = Settings(data_dir=tmp_path, web_dist=tmp_path / "no-web")
    with TestClient(create_app(settings), base_url="http://127.0.0.1:8765") as client:
        assert client.post("/api/settings/interpretation-window", json=body).status_code == 422
        assert client.get("/api/settings/interpretation-window").json() == {"start": "02:00", "end": "07:00"}


@pytest.mark.parametrize("kind", ["initial", "pst_add", "nightly", "sync"])
def test_build_recent_deferred_still_renders_and_indexes(tmp_path: Path, kind: str) -> None:
    from datetime import datetime

    from features.ingestion.test_waves import factory as wave_factory
    from features.interpretation.test_recent import Clock, Models, add_mail
    from mailmgr.core.llm import LlmGateway, MemoryCredentialStore
    from mailmgr.features.interpretation.recent import RECENT, RecentJob

    store = open_store(tmp_path)
    calls = []
    add_mail(store, 1, "2026-11-09")
    # 정규화는 이 시험의 가짜 핸들러 범위 밖이다. 이미 현재 판으로 만든 본문을 쓴다.
    from mailmgr.features.ingestion.normalize import NORMALIZER_VERSION

    with store.batch() as conn:
        conn.execute("UPDATE mail_body SET normalizer_version=?", (NORMALIZER_VERSION,))
    clock = Clock()
    clock.now = datetime(2026, 11, 9, 12)
    fake = Models(clock)

    class Handler:
        def __init__(self, inner: Any) -> None:
            self.inner, self.kind = inner, inner.kind
            self.lease = getattr(inner, "lease", None)
            self._seen: set[int] = set()

        def run_batch(self, ctx: BatchContext, cursor: object) -> BatchResult:
            if ctx.job_id not in self._seen:
                calls.append(self.kind)
                self._seen.add(ctx.job_id)
            return self.inner.run_batch(ctx, cursor)

        def finish(self) -> None:
            finish = getattr(self.inner, "finish", None)
            if finish:
                finish()

    def factory(*_: Any) -> Any:
        gw = LlmGateway(MemoryCredentialStore(), tmp_path / "logs", fake)
        jobs = {k: Handler(job) for k, job in wave_factory(store, Settings(data_dir=tmp_path)).items()}
        jobs[RECENT] = RecentJob(store.blobs, tmp_path / "okf", lambda *_: "indexed", gw, clock=clock)
        return jobs

    try:
        assert "interpretation.recent" in PIPELINE
        assert "interpretation.files" not in PIPELINE and "interpretation.mails" not in PIPELINE
        bid = enqueue(store, kind)
        worker = BuildWorker(Settings(data_dir=tmp_path), factory)
        while worker.run_next(store):
            pass
        expected = [k for k in PIPELINE if k != RECENT]
        expected += ["ingestion.okf_render", "search.index"]
        assert calls == expected
        assert store.writer.execute("SELECT state FROM build WHERE id=?", (bid,)).fetchone()[0] == "done"
        result = store.writer.execute(
            "SELECT result FROM build_step WHERE build_id=? AND kind='interpretation.recent'", (bid,)
        ).fetchone()[0]
        assert json.loads(result)["deferred"] is True
        assert json.loads(result)["remaining_mails"] == 1
        assert fake.calls == []
        assert calls[-2:] == ["ingestion.okf_render", "search.index"]
    finally:
        store.close()


def test_recent_failures_retry_through_old_handlers_outside_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from features.interpretation.test_recent import Clock, Models, add_mail
    from mailmgr.app import server
    from mailmgr.core.jobs import JobRunner, JobState
    from mailmgr.core.llm import LlmGateway, MemoryCredentialStore
    from mailmgr.features.interpretation.recent import RECENT, RecentJob
    from mailmgr.features.interpretation.service import FILES, MAILS, FilesJob, MailsJob

    store = open_store(tmp_path)
    add_mail(store, 1, "2026-11-09", file=True)
    store.writer.execute(
        "INSERT INTO triage_override(mail_id,state,created_at) VALUES (1,'indexed','2026-11-09')"
    )

    def broken(*_: Any) -> Any:
        raise RuntimeError("시험 항목 실패")

    gw = LlmGateway(MemoryCredentialStore(), tmp_path / "logs", broken)
    job = RecentJob(store.blobs, tmp_path / "okf", lambda *_: "indexed", gw, clock=Clock())
    runner = JobRunner(store, {RECENT: job})
    jid = runner.submit(RECENT)
    assert runner.run(jid) == JobState.DONE
    assert store.writer.execute("SELECT COUNT(*) FROM job_failure WHERE resolved=0").fetchone()[0] == 2
    assert runner.run(runner.submit(RECENT)) == JobState.DONE
    assert store.writer.execute("SELECT COUNT(*) FROM job_failure WHERE resolved=0").fetchone()[0] == 2
    bid = enqueue(store, "nightly", steps=[(RECENT, {})])
    with store.batch() as c:
        c.execute("UPDATE build SET state='done' WHERE id=?", (bid,))
        c.execute("UPDATE build_step SET job_id=? WHERE build_id=?", (jid, bid))
        c.execute(
            "UPDATE setting SET value=? WHERE key='interpretation.window'",
            (json.dumps({"start": "00:00", "end": "00:01"}),),
        )
    store.close()
    fake = Models(Clock())

    def factory(store: Any, settings: Settings) -> Any:
        good = LlmGateway(MemoryCredentialStore(), tmp_path / "logs", fake)
        return {
            FILES: FilesJob(store.blobs, lambda *_: "indexed", good),
            MAILS: MailsJob(tmp_path / "okf", lambda *_: "indexed", good),
        }

    monkeypatch.setattr(server, "BuildWorker", lambda settings: BuildWorker(settings, factory=factory))
    settings = Settings(data_dir=tmp_path, web_dist=tmp_path / "no-web")
    with TestClient(create_app(settings), base_url="http://127.0.0.1:8765") as client:
        retry = client.post(f"/api/builds/{bid}/retry", json={})
        assert retry.status_code == 200
        retry_id = retry.json()["id"]
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            builds = client.get("/api/builds/current").json()["items"]
            target = next(b for b in builds if b["id"] == retry_id)
            if target["state"] in {"done", "failed"}:
                break
            time.sleep(0.01)
        assert target["state"] == "done"
        assert [s["kind"] for s in target["steps"]] == [FILES, MAILS]
        assert client.get(f"/api/builds/{bid}/failures").json()["items"] == []
    assert len(fake.calls) == 2
