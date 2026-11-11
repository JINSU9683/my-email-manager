"""묶음 B의 상태 계약·단계 합산·취소 경계 회귀 시험."""

from __future__ import annotations

import logging
from contextlib import closing
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from mailmgr.app.assembly import open_store
from mailmgr.app.build.worker import BuildWorker, enqueue
from mailmgr.app.config import Settings
from mailmgr.app.server import create_app


def test_health_safe_error_and_polling(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    activities = []
    monkeypatch.setattr(BuildWorker, "activity", lambda self: activities.append(1))
    with TestClient(create_app(Settings(data_dir=tmp_path)), base_url="http://127.0.0.1:8765") as client:
        healthy = client.get("/api/health").json()
        assert healthy["connected"] is True
        assert healthy["recent_error"] is None
        assert "build" in healthy and "search_warmup" in healthy
        try:
            raise RuntimeError("SECRET mail body API_KEY")
        except RuntimeError:
            logging.getLogger("mailmgr.test").exception("SECRET")
        value = client.get("/api/health").json()
        assert value["recent_error"]["time"]
        assert value["recent_error"]["summary"] == "서버 처리 중 오류 발생"
        assert "SECRET" not in str(value)
        assert not activities


def test_stage_rows_combine_waves_keep_counts_after_finish(tmp_path: Path) -> None:
    from mailmgr.app.build.api import stage_progress

    with closing(open_store(tmp_path)) as store:
        previous = enqueue(store, "retry", steps=[("search.index", {})])
        bid = enqueue(store, "retry", steps=[("search.index", {"wave": n}) for n in range(1, 4)])
        with store.batch() as conn:
            for step in conn.execute("SELECT id,build_id FROM build_step").fetchall():
                job = conn.execute(
                    "INSERT INTO job(kind,state,progress_done,progress_total,created_at,finished_at)"
                    " VALUES ('search.index','done',3,3,'2026-11-12','2026-11-12')"
                )
                conn.execute("UPDATE build_step SET job_id=? WHERE id=?", (job.lastrowid, step[0]))
            conn.execute("UPDATE build SET state='done' WHERE id=?", (previous,))
            conn.execute("UPDATE build SET state='running' WHERE id=?", (bid,))
        rows = stage_progress(store.writer, bid)
        assert len(rows) == 7
        row = next(r for r in rows if r["kind"] == "search.index")
        assert (row["processed"], row["cumulative"], row["state"]) == (9, 12, "done")
        with store.batch() as conn:
            conn.execute("UPDATE build SET state='done' WHERE id=?", (bid,))
        after = stage_progress(store.writer, bid)
        assert all(r["state"] == "queued" for r in after)
        assert after[-1]["processed"] == 9 and after[-1]["last_at"]


def test_health_pause_reason_resume_time_and_step(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(BuildWorker, "start", lambda self: None)
    monkeypatch.setattr(
        BuildWorker, "activity_status", lambda self: {"active": True, "resume_in_seconds": 120}
    )
    with closing(open_store(tmp_path)) as store:
        bid = enqueue(store, "retry", steps=[("search.index", {})])
        with store.batch() as conn:
            conn.execute("UPDATE build SET state='paused',pause_reason='user_active' WHERE id=?", (bid,))
    with TestClient(create_app(Settings(data_dir=tmp_path)), base_url="http://127.0.0.1:8765") as client:
        build = client.get("/api/health").json()["build"]
        assert build["pause_reason"] == "user_active" and build["resume_in_seconds"] == 120
        assert build["resume_at"] and build["kind"] == "search.index"
        with closing(open_store(tmp_path)) as store, store.batch() as conn:
            conn.execute("UPDATE build SET pause_reason='user' WHERE id=?", (bid,))
        manual = client.get("/api/health").json()["build"]
        assert manual["pause_reason"] == "user" and manual["resume_at"] is None


def test_recent_build_errors_are_safe_and_bounded(tmp_path: Path) -> None:
    from mailmgr.app.build.api import recent_build_errors

    with closing(open_store(tmp_path)) as store:
        for _ in range(25):
            bid = enqueue(store, "retry", steps=[])
            with store.batch() as conn:
                conn.execute("UPDATE build SET state='failed',error='SECRET mail body' WHERE id=?", (bid,))
        errors = recent_build_errors(store.writer)
        assert len(errors) == 20
        assert all(item["time"] for item in errors)
        assert "SECRET" not in str(errors)


def test_interpretation_retry_counts_in_recent_stage(tmp_path: Path) -> None:
    from mailmgr.app.build.api import stage_progress

    with closing(open_store(tmp_path)) as store:
        bid = enqueue(store, "retry", steps=[("interpretation.files", {}), ("interpretation.mails", {})])
        with store.batch() as conn:
            for step in conn.execute("SELECT id,kind FROM build_step WHERE build_id=?", (bid,)).fetchall():
                job = conn.execute(
                    "INSERT INTO job(kind,state,progress_done,created_at) VALUES (?,'done',2,'2026-11-12')",
                    (step[1],),
                )
                conn.execute("UPDATE build_step SET job_id=? WHERE id=?", (job.lastrowid, step[0]))
            conn.execute("UPDATE build SET state='done' WHERE id=?", (bid,))
        recent = next(
            row for row in stage_progress(store.writer, bid) if row["kind"] == "interpretation.recent"
        )
        assert recent["processed"] == 4 and recent["cumulative"] == 4
