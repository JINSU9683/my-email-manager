from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from mailmgr.app import server
from mailmgr.app.assembly import open_store
from mailmgr.app.build.api import build_status, recent_build_errors, stage_progress
from mailmgr.app.build.worker import BuildWorker, enqueue, resume
from mailmgr.app.config import Settings
from mailmgr.core.jobs import BatchContext, BatchResult, JobRunner, JobState
from mailmgr.core.store import CORE_MIGRATIONS, Store


@pytest.mark.parametrize("last_batch", [False, True])
@pytest.mark.parametrize("shutdown", [False, True])
def test_cancel_commits_current_item_and_wins_over_pause_and_shutdown(
    tmp_path: Path, last_batch: bool, shutdown: bool
) -> None:
    store = open_store(tmp_path)
    bid = enqueue(store, "sync", steps=[("test", {}), ("unused", {})])
    assert bid is not None
    calls = []

    class Handler:
        kind = "test"

        def run_batch(self, ctx: BatchContext, cursor: object) -> BatchResult:
            calls.append(cursor)
            ctx.conn.execute("INSERT INTO mail(subject,created_at) VALUES ('보존','2026-11-12')")
            ctx.record_failure("test", "mail:1", "항목 실패")
            worker.pause(bid)
            worker.activity()
            worker.cancel(bid)
            if shutdown:
                worker.close()
            return BatchResult(1, 1, last_batch, 2)

    worker = BuildWorker(Settings(data_dir=tmp_path), lambda *_: {"test": Handler()})
    assert worker.run_next(store)
    row = store.writer.execute("SELECT * FROM build").fetchone()
    assert row["state"] == "cancelled"
    assert row["finished_at"] and row["pause_reason"] is None and row["error"] is None
    job = store.writer.execute("SELECT * FROM job").fetchone()
    assert job["progress_done"] == 1
    assert job["state"] == ("done" if last_batch else "failed")
    assert bool(json.loads(job["params"]).get("cancelled")) is not last_batch
    assert store.writer.execute("SELECT subject FROM mail").fetchone()[0] == "보존"
    assert build_status(store, bid)["steps"][0]["failures"] == 0
    assert recent_build_errors(store.writer) == []
    assert all(stage["error"] is None for stage in stage_progress(store.writer, bid))
    assert "sync cancelled 1" in (tmp_path / "logs/run.log").read_text(encoding="utf-8")
    with pytest.raises(ValueError):
        resume(store, bid)
    assert enqueue(store, "hourly", steps=[]) is not None
    assert calls == [None]
    store.close()


@pytest.mark.parametrize("state", ["queued", "paused", "failed"])
def test_cancel_api_finishes_idle_builds_and_rejects_terminal_or_rebuild(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    settings = Settings(data_dir=tmp_path)
    store = open_store(tmp_path)
    # paused 상태로 시작해 worker가 시험용 단계를 먼저 실행하지 못하게 한다.
    with store.batch() as conn:
        conn.execute("INSERT INTO build(kind,state,created_at) VALUES ('initial','paused','2026-11-12')")
        conn.execute("INSERT INTO job(kind,state,created_at) VALUES ('test','failed','2026-11-12')")
        conn.execute("INSERT INTO build_step(build_id,seq,kind,params,job_id) VALUES (1,0,'test','{}',1)")
        conn.execute(
            "INSERT INTO job_failure(job_id,stage,item_ref,error,last_at)"
            " VALUES (1,'test','mail:1','실패','2026-11-12')"
        )
        conn.execute(
            "INSERT INTO build(kind,state,created_at) VALUES ('rebuild_index','paused','2026-11-12')"
        )
        conn.execute("INSERT INTO build(kind,state,created_at) VALUES ('retry','done','2026-11-12')")
    monkeypatch.setattr(server.SearchRuntime, "start_warmup", lambda self: None)
    monkeypatch.setattr(BuildWorker, "run_next", lambda self, store: False)
    with TestClient(server.create_app(settings), base_url="http://127.0.0.1:8765") as client:
        with store.batch() as conn:
            conn.execute("UPDATE build SET state=? WHERE id=1", (state,))
        assert client.post("/api/builds/1/cancel").status_code == 200
        item = next(b for b in client.get("/api/builds/current").json()["items"] if b["id"] == 1)
        assert item["state"] == "cancelled" and item["cancelling"] is False
        assert client.get("/api/builds/1/failures").json() == {"items": []}
        assert client.post("/api/builds/1/resume").status_code == 409
        assert client.post("/api/builds/1/retry", json={}).status_code == 409
        assert client.post("/api/builds/1/cancel").status_code == 409
        assert client.post("/api/builds/2/cancel").status_code == 409
        assert client.post("/api/builds/3/cancel").status_code == 409
        assert client.post("/api/builds/999/cancel").status_code == 404
        assert client.get("/api/health").json()["recent_error"] is None
        assert client.get("/api/builds/current").json()["recent_errors"] == []
    store.close()


def test_running_cancel_api_returns_before_item_finishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entered, release = threading.Event(), threading.Event()

    class Handler:
        kind = "test"

        def run_batch(self, ctx: BatchContext, cursor: object) -> BatchResult:
            entered.set()
            assert release.wait(5)
            return BatchResult(1, 1, False)

    worker = BuildWorker(Settings(data_dir=tmp_path), lambda *_: {"test": Handler()})
    monkeypatch.setattr(server, "BuildWorker", lambda _: worker)
    monkeypatch.setattr(server.SearchRuntime, "start_warmup", lambda self: None)
    store = open_store(tmp_path)
    enqueue(store, "retry", steps=[("test", {})])
    with TestClient(
        server.create_app(Settings(data_dir=tmp_path)), base_url="http://127.0.0.1:8765"
    ) as client:
        try:
            assert entered.wait(5)
            assert client.post("/api/builds/1/cancel").status_code == 200
            item = client.get("/api/builds/current").json()["items"][0]
            assert item["cancelling"] is True and item["pausing"] is False
            assert client.post("/api/builds/1/resume").status_code == 409
        finally:
            release.set()
    assert store.writer.execute("SELECT state FROM build").fetchone()[0] == "cancelled"
    store.close()


def test_cancel_migration_preserves_rows_and_foreign_keys(tmp_path: Path) -> None:
    from mailmgr.app.schema import APP_MIGRATIONS

    store = Store(tmp_path)
    store.migrate([*CORE_MIGRATIONS, *APP_MIGRATIONS[:6]])
    with store.batch() as conn:
        conn.execute(
            "INSERT INTO build(id,kind,state,created_at,pause_reason)"
            " VALUES (3,'initial','paused','2026-11-12','user')"
        )
        conn.execute("INSERT INTO job(id,kind,state,created_at) VALUES (7,'test','done','2026-11-12')")
        conn.execute(
            "INSERT INTO build_step(id,build_id,seq,kind,params,job_id,result)"
            " VALUES (9,3,0,'test','{}',7,'{}')"
        )
    before = tuple(store.writer.execute("SELECT * FROM build_step").fetchone())
    store.migrate(APP_MIGRATIONS[:7])
    assert tuple(store.writer.execute("SELECT * FROM build_step").fetchone()) == before
    with store.batch() as conn:
        conn.execute("UPDATE build SET state='cancelled' WHERE id=3")
    assert not store.writer.execute("PRAGMA foreign_key_check").fetchall()
    assert (
        store.writer.execute("SELECT MAX(version) FROM schema_migration WHERE namespace='app'").fetchone()[0]
        == 7
    )
    store.close()


def test_cancelled_jobs_cannot_run_or_supply_retry_items(tmp_path: Path) -> None:
    store = open_store(tmp_path)

    class Handler:
        kind = "test"

        def run_batch(self, ctx: BatchContext, cursor: object) -> BatchResult:
            assert ctx.failed_items("test", "", 10) == []
            assert ctx.failed_count("test", "") == 0
            return BatchResult(None, 0, True)

    runner = JobRunner(store, {"test": Handler()})
    cancelled = runner.submit("test", {"cancelled": True})
    with store.batch() as conn:
        conn.execute("UPDATE job SET state='failed' WHERE id=?", (cancelled,))
        conn.execute(
            "INSERT INTO job_failure(job_id,stage,item_ref,error,last_at)"
            " VALUES (?,'test','mail:1','실패','2026-11-12')",
            (cancelled,),
        )
    assert runner.run(cancelled) == JobState.FAILED
    assert runner.run(runner.submit("test")) == JobState.DONE
    store.close()


def test_outlook_retry_wait_stops_without_fallback(tmp_path: Path) -> None:
    from mailmgr.core.outlook import OutlookUnavailableError
    from mailmgr.features.ingestion.com_job import sync_outlook

    elapsed = 0.0
    attempts = []

    def sleep(seconds: float) -> None:
        nonlocal elapsed
        assert seconds <= 0.25
        elapsed += seconds

    def down(launch: bool) -> None:
        attempts.append(launch)
        raise OutlookUnavailableError("꺼짐")

    store = open_store(tmp_path)
    result = sync_outlook(
        store,
        JobRunner(store, {}),
        source_id=1,
        mode="full",
        allow_launch=True,
        connect=down,
        sleep=sleep,
        clock=lambda: elapsed,
        stop_requested=lambda: elapsed >= 0.5,
        fallback_pst_sources=[1],
    )
    assert result.state == JobState.PAUSED
    assert attempts == [True] and elapsed == 0.5
    assert store.writer.execute("SELECT COUNT(*) FROM job").fetchone()[0] == 0
    store.close()


def test_cancel_at_final_boundary_is_saved(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = open_store(tmp_path)
    worker = BuildWorker(Settings(data_dir=tmp_path), lambda *_: {})
    bid = enqueue(store, "sync", steps=[])
    assert bid is not None

    def next_wave(store: Store, current: int) -> bool:
        worker.cancel(current)
        return False

    monkeypatch.setattr(worker, "_next_wave", next_wave)
    worker.run_next(store)
    assert store.writer.execute("SELECT state FROM build").fetchone()[0] == "cancelled"
    store.close()


def test_cancelled_capture_marks_all_child_jobs_and_counts_them(tmp_path: Path) -> None:
    from mailmgr.app.build.worker import cancel_build

    store = open_store(tmp_path)
    bid = enqueue(store, "nightly", steps=[("app.outlook_sync", {})])
    assert bid is not None
    with store.batch() as conn:
        conn.execute("INSERT INTO job(kind,state,created_at,progress_done) VALUES ('test','paused','now',3)")
        conn.execute("INSERT INTO job(kind,state,created_at,progress_done) VALUES ('test','failed','now',2)")
        conn.execute(
            "UPDATE build_step SET job_id=2,result=? WHERE build_id=?",
            (json.dumps({"jobs": {"com:1": 1, "pst:2": 2}}), bid),
        )
    cancel_build(store, bid, Settings(data_dir=tmp_path))
    assert [r[0] for r in store.writer.execute("SELECT json_extract(params,'$.cancelled') FROM job")] == [
        1,
        1,
    ]
    assert "nightly cancelled 5" in (tmp_path / "logs/run.log").read_text(encoding="utf-8")
    store.close()


def test_next_periodic_wave_only_selects_unfinished_mail_after_cancel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from features.ingestion.test_waves import add_raw, factory
    from mailmgr.app.build import worker as module

    store = open_store(tmp_path)
    for mid in range(1, 4):
        add_raw(store, mid)
    first = True
    seen: list[list[int]] = []

    def handlers(store: Store, settings: Settings) -> dict:
        result = factory(store, settings)
        index = result["search.index"]
        run_batch = index.run_batch

        def run(ctx: BatchContext, cursor: object) -> BatchResult:
            nonlocal first
            outcome = run_batch(ctx, cursor)
            if outcome.done:
                seen.append(ctx.params["mail_ids"])
                if first:
                    first = False
                    worker.cancel(bid)
            return outcome

        monkeypatch.setattr(index, "run_batch", run)
        return result

    monkeypatch.setitem(module.WAVE_SIZES, "hourly", 1)
    worker = BuildWorker(Settings(data_dir=tmp_path), handlers)
    bid = enqueue(store, "hourly")
    assert bid is not None
    worker.run_next(store)
    assert store.writer.execute("SELECT state FROM build WHERE id=?", (bid,)).fetchone()[0] == "cancelled"
    monkeypatch.setitem(module.WAVE_SIZES, "hourly", 50)
    next_bid = enqueue(store, "hourly")
    assert next_bid is not None
    while worker.run_next(store):
        pass
    assert len(seen[0]) == 1 and len(seen[1]) == 2
    assert set(seen[0]).isdisjoint(seen[1])
    assert set(seen[0] + seen[1]) == {1, 2, 3}
    assert (
        store.writer.execute("SELECT COUNT(*) FROM index_source WHERE owner_kind='mail'").fetchone()[0] == 3
    )
    assert (
        store.writer.execute(
            "SELECT SUM(progress_done) FROM job WHERE kind='ingestion.normalize'"
        ).fetchone()[0]
        == 3
    )
    store.close()


def test_cancelled_nightly_does_not_notify_its_own_or_older_sync_failure(tmp_path: Path) -> None:
    from mailmgr.app.assembly import notify_decisions
    from mailmgr.app.build.worker import cancel_build

    store = open_store(tmp_path)
    with store.batch() as conn:
        conn.execute("INSERT INTO build(kind,state,created_at) VALUES ('nightly','failed','2026-11-11')")
        conn.execute("INSERT INTO build(kind,state,created_at) VALUES ('nightly','failed','2026-11-12')")
        for bid in (1, 2):
            conn.execute(
                "INSERT INTO build_step(build_id,seq,kind,params,result)"
                " VALUES (?,0,'app.outlook_sync','{}',?)",
                (bid, json.dumps({"state": "failed"})),
            )
    cancel_build(store, 2, Settings(data_dir=tmp_path))
    notices = []
    notify_decisions(store, Settings(data_dir=tmp_path), toast=lambda *args: notices.append(args) or True)
    assert notices == []
    assert (
        json.loads(
            store.writer.execute("SELECT value FROM setting WHERE key='sync.last_notice_build'").fetchone()[0]
        )
        == 2
    )
    store.close()


def test_outlook_stop_on_last_launch_does_not_start_fallback(tmp_path: Path) -> None:
    from mailmgr.core.outlook import OutlookUnavailableError
    from mailmgr.features.ingestion.com_job import sync_outlook

    attempts = 0

    def down(launch: bool) -> None:
        nonlocal attempts
        attempts += 1
        raise OutlookUnavailableError("꺼짐")

    store = open_store(tmp_path)
    result = sync_outlook(
        store,
        JobRunner(store, {}),
        source_id=1,
        mode="full",
        allow_launch=True,
        connect=down,
        sleep=lambda _: None,
        stop_requested=lambda: attempts == 4,
        fallback_pst_sources=[1],
    )
    assert result.state == JobState.PAUSED
    assert attempts == 4
    store.close()


@pytest.mark.parametrize("prepared", [False, True])
def test_job_stop_does_not_overwrite_cancellation_saved_at_boundary(tmp_path: Path, prepared: bool) -> None:
    store = open_store(tmp_path)

    class Handler:
        kind = "test"

        def run_batch(self, ctx: BatchContext, cursor: object) -> BatchResult:
            pytest.fail("취소 뒤 항목을 실행하면 안 됩니다")

        def prepare_batch(self, ctx: BatchContext, cursor: object) -> None:
            pass

    runner = JobRunner(store, {"test": Handler()})
    jid = runner.submit("test")
    checks = 0

    def stop() -> bool:
        nonlocal checks
        checks += 1
        if prepared and checks == 1:
            return False
        with store.batch() as conn:
            conn.execute(
                "UPDATE job SET state='failed',params=? WHERE id=?", (json.dumps({"cancelled": True}), jid)
            )
        return True

    assert runner.run(jid, stop_requested=stop) == JobState.PAUSED
    assert store.writer.execute("SELECT state FROM job WHERE id=?", (jid,)).fetchone()[0] == "failed"
    store.close()


@pytest.mark.parametrize("action", ["pause", "cancel", "close"])
def test_build_stops_during_outlook_retry_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    from functools import partial

    from mailmgr.app.build import runs
    from mailmgr.core.outlook import OutlookUnavailableError
    from mailmgr.features.ingestion.com_job import sync_outlook

    store = open_store(tmp_path)
    bid = enqueue(
        store, "sync", steps=[("app.outlook_sync", {"source_id": 1, "mode": "full", "allow_launch": True})]
    )
    assert bid is not None
    worker = BuildWorker(Settings(data_dir=tmp_path), lambda *_: {})
    elapsed = 0.0
    attempts = []

    def sleep(seconds: float) -> None:
        nonlocal elapsed
        assert seconds <= 0.25
        elapsed += seconds
        worker.close() if action == "close" else getattr(worker, action)(bid)

    def down(launch: bool) -> None:
        attempts.append(launch)
        raise OutlookUnavailableError("꺼짐")

    monkeypatch.setattr(runs, "connect_outlook", down)
    monkeypatch.setattr(runs, "sync_outlook", partial(sync_outlook, sleep=sleep, clock=lambda: elapsed))
    worker.run_next(store)
    expected = {"pause": "paused", "cancel": "cancelled", "close": "running"}[action]
    assert store.writer.execute("SELECT state FROM build").fetchone()[0] == expected
    assert attempts == [True] and elapsed == 0.25
    store.close()
