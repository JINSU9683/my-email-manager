from __future__ import annotations

import json
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from mailmgr.app.assembly import notify_decisions, open_store
from mailmgr.app.build.worker import PIPELINE, BuildWorker, enqueue
from mailmgr.app.config import Settings
from mailmgr.core.jobs import BatchContext, BatchResult


def test_regular_queue_deduplicates_and_hourly_has_no_interpretation(tmp_path: Path) -> None:
    store = open_store(tmp_path)
    try:
        bid = enqueue(store, "hourly")
        assert enqueue(store, "hourly") is None
        steps = [r[0] for r in store.writer.execute("SELECT kind FROM build_step WHERE build_id=?", (bid,))]
        assert steps == [p for p in PIPELINE if not p.startswith("interpretation.")]
        night = enqueue(store, "nightly")
        with store.batch() as conn:
            conn.execute("UPDATE build SET state='done' WHERE id=?", (bid,))
            conn.execute("UPDATE build SET state='running' WHERE id=?", (night,))
        assert enqueue(store, "hourly") is None
        assert enqueue(store, "nightly") == night
        assert store.writer.execute("SELECT COUNT(*) FROM build").fetchone()[0] == 2
    finally:
        store.close()


@pytest.mark.parametrize(("hour", "elapsed", "runs"), [(10, 0, True), (12, 0, False), (10, 35, False)])
def test_hourly_runs_ai_in_weekend_window_with_time_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hour: int, elapsed: int, runs: bool
) -> None:
    from mailmgr.app.build import worker

    at = datetime(2026, 11, 14, hour).astimezone()

    class Clock(datetime):
        @classmethod
        def now(cls) -> datetime:
            return at

    class Handler:
        def __init__(self, kind: str) -> None:
            self.kind = kind

        def run_batch(self, ctx: BatchContext, cursor: object) -> BatchResult:
            return BatchResult(None, 0, True)

    monkeypatch.setattr(worker, "datetime", Clock)
    with closing(open_store(tmp_path)) as store:
        store.config.set(
            "interpretation.window",
            {"weekday": {"start": "02:00", "end": "07:00"}, "weekend": {"start": "09:00", "end": "11:00"}},
        )
        bid = enqueue(store, "hourly")
        with store.batch() as conn:
            conn.execute(
                "UPDATE build SET created_at=? WHERE id=?",
                ((at - timedelta(minutes=elapsed)).isoformat(), bid),
            )
        BuildWorker(Settings(data_dir=tmp_path), lambda *_: {k: Handler(k) for k in PIPELINE}).run_next(store)
        steps = [
            row[0]
            for row in store.writer.execute(
                "SELECT kind FROM build_step WHERE build_id=? AND kind LIKE 'interpretation.%' ORDER BY seq",
                (bid,),
            )
        ]
        assert steps == (
            ["interpretation.recent", "interpretation.signatures", "interpretation.person_cards"]
            if runs
            else []
        )


@pytest.mark.parametrize("state", ["queued", "running", "paused", "failed"])
@pytest.mark.parametrize("kind", ["initial", "hourly", "nightly", "sync"])
def test_hourly_skips_oldest_unfinished_and_resets(tmp_path: Path, state: str, kind: str) -> None:
    with closing(open_store(tmp_path)) as store:
        first = enqueue(store, kind)
        with store.batch() as conn:
            conn.execute("UPDATE build SET state=? WHERE id=?", (state, first))
        enqueue(store, "pst_add")
        for count in (1, 2):
            assert enqueue(store, "hourly") is None
            value = json.loads(
                store.writer.execute(
                    "SELECT value FROM setting WHERE key='schedule.hourly_skipped'"
                ).fetchone()[0]
            )
            assert value["count"] == count
            assert value["build_id"] == first
            assert value["last_at"].endswith("Z")
        with store.batch() as conn:
            conn.execute("UPDATE build SET state='done'")
        assert enqueue(store, "hourly") is not None
        assert (
            store.writer.execute("SELECT 1 FROM setting WHERE key='schedule.hourly_skipped'").fetchone()
            is None
        )


@pytest.mark.parametrize("kind", ["nightly", "sync"])
def test_other_regular_builds_keep_same_kind_deduplication(tmp_path: Path, kind: str) -> None:
    with closing(open_store(tmp_path)) as store:
        enqueue(store, "initial")
        bid = enqueue(store, kind)
        assert bid is not None
        assert enqueue(store, kind) == bid


def test_hourly_cli_logs_skip_for_paused_build(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from mailmgr.app.build import run_cli

    with closing(open_store(tmp_path)) as store:
        bid = enqueue(store, "initial")
        with store.batch() as conn:
            conn.execute("UPDATE build SET state='paused' WHERE id=?", (bid,))
    monkeypatch.setattr(run_cli, "request_server", lambda *_: False)
    assert run_cli.run_once(Settings(data_dir=tmp_path), "hourly") == 0
    assert "hourly skipped" in (tmp_path / "logs/run.log").read_text()
    with closing(open_store(tmp_path)) as store:
        assert store.writer.execute("SELECT COUNT(*) FROM build").fetchone()[0] == 1


@pytest.mark.parametrize("running", [False, True])
def test_nightly_runs_pending_before_sync_and_records_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, running: bool
) -> None:
    from mailmgr.app.build import runs
    from mailmgr.app.build.worker import WAVE_PIPELINE
    from mailmgr.core.jobs import JobState
    from mailmgr.features.ingestion.com_job import SyncResult

    store = open_store(tmp_path)
    calls: list[str] = []
    with store.batch() as conn:
        conn.execute(
            "INSERT INTO source(id,kind,path,display_name,status)"
            " VALUES (1,'pst','fake','PST','pending_locked')"
        )
        conn.execute("INSERT INTO source(id,kind,display_name) VALUES (2,'outlook','Outlook')")
        conn.execute("INSERT INTO folder(source_id,folder_key,path,watched) VALUES (2,'f','inbox',1)")
        conn.execute("INSERT INTO setting VALUES ('sync.fallback_pst','[1]')")

    class Handler:
        def __init__(self, kind: str) -> None:
            self.kind = kind

        def run_batch(self, ctx: BatchContext, cursor: object) -> BatchResult:
            calls.append(self.kind)
            return BatchResult(None, 2, True)

    def sync(*args: object, **kwargs: object) -> SyncResult:
        calls.append("sync")
        assert kwargs["allow_launch"] is True
        assert kwargs["mode"] == "full"
        assert kwargs["fallback_pst_sources"] == [1]
        assert kwargs["fetch_limit"] == 2000
        return SyncResult("pst_fallback", JobState.DONE)

    monkeypatch.setattr(runs, "outlook_running", lambda: running)
    monkeypatch.setattr(runs, "sync_outlook", sync)
    bid = enqueue(store, "nightly")
    worker = BuildWorker(
        Settings(data_dir=tmp_path), lambda *_: {k: Handler(k) for k in (*PIPELINE, "ingestion.pst_capture")}
    )
    while worker.run_next(store):
        pass
    assert calls == ([] if running else ["ingestion.pst_capture"]) + [
        "sync",
        *WAVE_PIPELINE,
        "interpretation.recent",
        "interpretation.signatures",
        "interpretation.person_cards",
        "ingestion.okf_render",
        "search.index",
    ]
    results = [
        json.loads(r[0])
        for r in store.writer.execute(
            "SELECT result FROM build_step WHERE build_id=? AND kind='app.outlook_sync'", (bid,)
        )
    ]
    assert results[0]["path"] == "pst_fallback"
    assert store.writer.execute("SELECT state FROM build WHERE id=?", (bid,)).fetchone()[0] == "done"
    assert (tmp_path / "logs/run.log").read_text().split()[1] == "nightly"
    store.close()


def test_hourly_fetch_budget_is_shared_across_mailboxes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from features.ingestion.test_com_job import INBOX, FakeMailbox
    from mailmgr.app.build import runs
    from mailmgr.features.ingestion.adapters.outlook_com import ComFolder
    from mailmgr.features.ingestion.com_job import COM_CAPTURE, ComCaptureJob, register_outlook

    store = open_store(tmp_path)
    boxes = [FakeMailbox(), FakeMailbox()]
    for i, box in enumerate(boxes):
        for number in range(130):
            box.add(f"box{i}-{number}", number)
        with store.batch() as conn:
            register_outlook(conn, box, [ComFolder(INBOX.entry_id, f"store{i}", INBOX.path)])
    sessions = iter(boxes)

    class Session:
        def __init__(self) -> None:
            self.box = next(sessions)

        def mailbox(self) -> FakeMailbox:
            return self.box

        def close(self) -> None:
            pass

    monkeypatch.setattr(runs, "connect_outlook", lambda launch: Session())
    enqueue(
        store,
        "hourly",
        steps=[
            ("app.outlook_sync", {"source_id": sid, "mode": "incremental", "allow_launch": False})
            for sid in (1, 2)
        ],
    )
    BuildWorker(
        Settings(data_dir=tmp_path),
        lambda *_: {COM_CAPTURE: ComCaptureJob(store.blobs, lambda: pytest.fail("직접 연결 금지"), pause=0)},
    ).run_next(store)
    assert len(boxes[0].fetched) == 130
    assert len(boxes[1].fetched) == 70
    assert store.writer.execute("SELECT COUNT(*) FROM mail").fetchone()[0] == 200
    store.close()


def test_hourly_outlook_off_never_launches_and_keeps_light_pipeline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mailmgr.app.build import runs
    from mailmgr.core.outlook import OutlookUnavailableError

    store = open_store(tmp_path)
    with store.batch() as conn:
        conn.execute("INSERT INTO source(kind,display_name) VALUES ('outlook','Outlook')")
        conn.execute("INSERT INTO folder(source_id,folder_key,path,watched) VALUES (1,'inbox','inbox',1)")
    connects: list[bool] = []
    calls: list[str] = []

    def down(launch: bool) -> None:
        connects.append(launch)
        raise OutlookUnavailableError("꺼짐")

    class Handler:
        def __init__(self, kind: str) -> None:
            self.kind = kind

        def run_batch(self, ctx: BatchContext, cursor: object) -> BatchResult:
            calls.append(self.kind)
            return BatchResult(None, 0, True)

    monkeypatch.setattr(runs, "connect_outlook", down)
    enqueue(store, "hourly")
    BuildWorker(Settings(data_dir=tmp_path), lambda *_: {k: Handler(k) for k in PIPELINE}).run_next(store)
    assert connects == [False]
    assert calls == [p for p in PIPELINE if not p.startswith("interpretation.")]
    result = json.loads(
        store.writer.execute("SELECT result FROM build_step WHERE kind='app.outlook_sync'").fetchone()[0]
    )
    assert result == {"path": "skipped", "state": "done"}
    store.close()


def test_unexpected_sync_failure_is_persisted_for_notice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mailmgr.app.build import runs

    def fail(*args: object, **kwargs: object) -> None:
        raise RuntimeError("민감한 내부 오류는 결과에 저장하지 않음")

    monkeypatch.setattr(runs, "sync_outlook", fail)
    store = open_store(tmp_path)
    enqueue(
        store, "nightly", steps=[("app.outlook_sync", {"source_id": 1, "mode": "full", "allow_launch": True})]
    )
    BuildWorker(Settings(data_dir=tmp_path), lambda *_: {}).run_next(store)
    result = json.loads(store.writer.execute("SELECT result FROM build_step").fetchone()[0])
    assert result["path"] == "failed" and result["state"] == "failed"
    assert "민감" not in str(result)
    store.close()


def test_schedule_migration_preserves_build_and_job_links(tmp_path: Path) -> None:
    import sqlite3

    from mailmgr.app.schema import APP_MIGRATIONS
    from mailmgr.core.store import CORE_MIGRATIONS, Store

    store = Store(tmp_path)
    store.migrate([*CORE_MIGRATIONS, *APP_MIGRATIONS[:2]])
    with store.batch() as conn:
        conn.execute(
            "INSERT INTO job(id,kind,state,params,created_at) VALUES (7,'test','done','{}','2026-11-09')"
        )
        conn.execute(
            "INSERT INTO build(id,kind,state,created_at) VALUES (3,'initial','running','2026-11-09')"
        )
        conn.execute(
            "INSERT INTO build_step(id,build_id,seq,kind,params,job_id) VALUES (9,3,0,'test','{}',7)"
        )
    store.migrate(APP_MIGRATIONS)
    assert tuple(store.writer.execute("SELECT id,build_id,job_id FROM build_step").fetchone()) == (9, 3, 7)
    assert not store.writer.execute("PRAGMA foreign_key_check").fetchall()
    with pytest.raises(sqlite3.IntegrityError), store.batch() as conn:
        conn.execute("INSERT INTO build_step(build_id,seq,kind,params) VALUES (999,0,'test','{}')")
    store.close()


def test_sync_com_pause_and_restart_reuses_job_and_closes_each_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mailmgr.app.build import runs
    from mailmgr.app.build.worker import resume
    from mailmgr.features.ingestion.com_job import COM_CAPTURE, ComCaptureJob

    store = open_store(tmp_path)
    with store.batch() as conn:
        conn.execute(
            "INSERT INTO source(kind,display_name,store_record_key) VALUES ('outlook','Outlook','s')"
        )
        for key in ("f1", "f2"):
            conn.execute("INSERT INTO folder(source_id,folder_key,path,watched) VALUES (1,?,?,1)", (key, key))
    folders: list[str] = []
    closed: list[bool] = []

    class Mailbox:
        def list_items(self, folder: object, since: object) -> list[object]:
            folders.append(folder.entry_id)
            if len(folders) == 1:
                worker.pause(bid)
            return []

    class Session:
        def mailbox(self) -> Mailbox:
            return Mailbox()

        def close(self) -> None:
            closed.append(True)

    monkeypatch.setattr(runs, "connect_outlook", lambda launch: Session())
    bid = enqueue(
        store, "sync", steps=[("app.outlook_sync", {"source_id": 1, "mode": "full", "allow_launch": True})]
    )

    def factory(*_: object) -> dict[str, ComCaptureJob]:
        return {COM_CAPTURE: ComCaptureJob(store.blobs, lambda: pytest.fail("직접 연결 금지"), pause=0)}

    worker = BuildWorker(Settings(data_dir=tmp_path), factory)
    worker.run_next(store)
    assert store.writer.execute("SELECT state FROM build").fetchone()[0] == "paused"
    assert folders == ["f1"] and closed == [True]
    resume(store, bid)
    worker = BuildWorker(Settings(data_dir=tmp_path), factory)
    worker.run_next(store)
    assert folders == ["f1", "f2"] and closed == [True, True]
    assert store.writer.execute("SELECT COUNT(*) FROM job").fetchone()[0] == 1
    assert store.writer.execute("SELECT state FROM build").fetchone()[0] == "done"
    result = json.loads(store.writer.execute("SELECT result FROM build_step").fetchone()[0])
    assert result["path"] == "com" and result["state"] == "done"
    store.close()


@pytest.mark.parametrize("pst_fails", [False, True])
def test_real_sync_orchestration_retries_then_fallback_and_notifies_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pst_fails: bool
) -> None:
    from mailmgr.app.build import runs
    from mailmgr.core import outlook
    from mailmgr.features.ingestion import com_job
    from mailmgr.features.ingestion.pst_job import PST_CAPTURE

    store = open_store(tmp_path)
    with store.batch() as conn:
        conn.execute("INSERT INTO source(kind,path,display_name) VALUES ('pst','fake','PST')")
        conn.execute("INSERT INTO source(kind,display_name) VALUES ('outlook','Outlook')")
        conn.execute("INSERT INTO folder(source_id,folder_key,path,watched) VALUES (2,'f','inbox',1)")
        conn.execute("INSERT INTO setting VALUES ('sync.fallback_pst','[1]')")
    launches: list[bool] = []
    delays: list[float] = []
    captured: list[int] = []

    def down(launch: bool) -> None:
        launches.append(launch)
        raise outlook.OutlookUnavailableError("연결 실패")

    monkeypatch.setattr(runs, "connect_outlook", down)
    monkeypatch.setattr(
        com_job,
        "launch_with_retries",
        lambda launch, **_: outlook.launch_with_retries(launch, sleep=delays.append),
    )

    class Pst:
        kind = PST_CAPTURE

        def run_batch(self, ctx: BatchContext, cursor: object) -> BatchResult:
            captured.append(ctx.params["source_id"])
            if pst_fails:
                raise OSError("읽기 실패")
            return BatchResult(None, 3, True)

    enqueue(
        store, "nightly", steps=[("app.outlook_sync", {"source_id": 2, "mode": "full", "allow_launch": True})]
    )
    BuildWorker(Settings(data_dir=tmp_path), lambda *_: {PST_CAPTURE: Pst()}).run_next(store)
    assert launches == [True] * 4 and delays == [900] * 3
    assert captured == [1]
    result = json.loads(store.writer.execute("SELECT result FROM build_step").fetchone()[0])
    assert result["path"] == "pst_fallback"
    assert result["state"] == ("failed" if pst_fails else "done")
    notices: list[str] = []
    notify_decisions(
        store, Settings(data_dir=tmp_path), toast=lambda title, body, url: notices.append(body) or True
    )
    assert bool(notices) == pst_fails
    store.close()


def test_nightly_failure_is_in_morning_notice_once(tmp_path: Path) -> None:
    store = open_store(tmp_path)
    bid = enqueue(store, "nightly", steps=[("app.outlook_sync", {"source_id": 1})])
    with store.batch() as conn:
        conn.execute(
            "UPDATE build_step SET result=? WHERE build_id=?",
            (json.dumps({"path": "failed", "state": "failed"}), bid),
        )
        conn.execute("UPDATE build SET state='failed' WHERE id=?", (bid,))
    notices: list[str] = []

    def toast(title: str, body: str, url: str) -> bool:
        notices.append(body)
        return True

    notify_decisions(store, Settings(data_dir=tmp_path), toast=toast)
    notify_decisions(store, Settings(data_dir=tmp_path), toast=toast)
    assert len(notices) == 1
    assert "메일 동기화 실패" in notices[0]
    store.close()
