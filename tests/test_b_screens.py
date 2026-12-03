"""묶음 B의 상태 계약·단계 합산·취소 경계 회귀 시험."""

from __future__ import annotations

import logging
from contextlib import closing
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from mailmgr.app.assembly import open_store
from mailmgr.app.build.worker import PIPELINE, BuildWorker, enqueue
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


def test_handled_item_failure_and_old_build_failure_do_not_stick_on_health(tmp_path: Path) -> None:
    """처리한 항목 실패와 이전 적재 실패가 서버 상태 배지에 계속 남지 않는다."""
    settings = Settings(data_dir=tmp_path)
    with closing(open_store(tmp_path)) as store, store.batch() as conn:
        conn.execute(
            "INSERT INTO build(kind,state,params,created_at,finished_at,error)"
            " VALUES ('hourly','failed','{}','2026-11-10T01:00:00Z','2026-11-10T01:05:00Z','x')"
        )
        conn.execute(
            "INSERT INTO build(kind,state,params,created_at,finished_at)"
            " VALUES ('hourly','done','{}','2026-11-12T01:00:00Z','2026-11-12T01:05:00Z')"
        )
    with TestClient(create_app(settings), base_url="http://127.0.0.1:8765") as client:
        # 예전 실패 뒤 성공한 적재가 있으면 지금 상태는 정상이다.
        assert client.get("/api/health").json()["recent_error"] is None
        # 한 통 실패는 격리·기록·재시도되는 정상 경로라 서버 오류가 아니다(적재 표에는 남는다).
        try:
            raise ValueError("broken mail")
        except ValueError:
            logging.getLogger("mailmgr.core.jobs.runner").exception(
                "", extra={"safe_event": "job_item_exception", "job_id": 1}
            )
        assert client.get("/api/health").json()["recent_error"] is None
    with closing(open_store(tmp_path)) as store, store.batch() as conn:
        conn.execute(
            "INSERT INTO build(kind,state,params,created_at,finished_at,error)"
            " VALUES ('hourly','failed','{}','2026-11-12T02:00:00Z','2026-11-12T02:05:00Z','x')"
        )
    with TestClient(create_app(settings), base_url="http://127.0.0.1:8765") as client:
        latest = client.get("/api/health").json()["recent_error"]
        assert latest == {"time": "2026-11-12T02:05:00Z", "summary": "가져오기 실행 실패"}


def test_recent_server_error_expires(monkeypatch: pytest.MonkeyPatch) -> None:
    from mailmgr.app import observability

    now = [1000.0]
    monkeypatch.setattr(observability.time, "monotonic", lambda: now[0])
    errors = observability.RecentErrors()
    errors.emit(logging.LogRecord("mailmgr", logging.ERROR, __file__, 1, "", None, None))
    assert errors.latest() is not None
    now[0] += observability.RECENT_ERROR_SECONDS + 1
    assert errors.latest() is None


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
        assert len(rows) == len(PIPELINE)
        row = next(r for r in rows if r["kind"] == "search.index")
        assert (row["processed"], row["cumulative"], row["state"]) == (9, 12, "done")
        with store.batch() as conn:
            conn.execute("UPDATE build SET state='done' WHERE id=?", (bid,))
        after = stage_progress(store.writer, bid)
        # 끝난 빌드에서 이번에 모두 끝난 단계는 "완료", 이번 빌드에 없던 단계는 "대기"로 보인다
        # (2026-11-26 파일럿 e2e).
        assert {r["kind"]: r["state"] for r in after}["search.index"] == "done"
        assert all(r["state"] == "queued" for r in after if r["kind"] != "search.index")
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
        with store.batch() as conn:
            job = conn.execute(
                "INSERT INTO job(kind,state,created_at) VALUES ('ingestion.normalize','done','2026-11-12')"
            ).lastrowid
            conn.execute(
                "INSERT INTO job_failure(job_id,stage,item_ref,error,last_at)"
                " VALUES (?,'normalize','mail:1','SECRET mail body','2099-01-01T00:00:00Z')",
                (job,),
            )
        item = recent_build_errors(store.writer)[0]
        # 어느 단계에서 실패했는지는 보이고, 메일 내용이 담길 수 있는 실패 문구는 보내지 않는다.
        assert item == {
            "time": "2099-01-01T00:00:00Z",
            "summary": "항목 처리 실패",
            "stage": "ingestion.normalize",
        }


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


def test_stage_partly_done_in_running_build_is_not_shown_as_waiting(tmp_path: Path) -> None:
    """2026-11-26 e2e: 앞 배치를 끝낸 단계가 다음 배치를 기다리며 "대기 · 처리 36"으로 보였다."""
    from mailmgr.app.build.api import stage_progress

    with closing(open_store(tmp_path)) as store:
        bid = enqueue(store, "pst_add", steps=[("search.index", {"wave": n}) for n in (1, 2)])
        with store.batch() as conn:
            for n, step in enumerate(conn.execute("SELECT id FROM build_step ORDER BY seq").fetchall()):
                state, done = ("done", 3) if n == 0 else ("queued", 0)
                job = conn.execute(
                    "INSERT INTO job(kind,state,progress_done,created_at)"
                    " VALUES ('search.index',?,?,'2026-11-26')",
                    (state, done),
                )
                conn.execute("UPDATE build_step SET job_id=? WHERE id=?", (job.lastrowid, step[0]))
            conn.execute("UPDATE build SET state='running' WHERE id=?", (bid,))
        row = next(r for r in stage_progress(store.writer, bid) if r["kind"] == "search.index")
        assert (row["state"], row["processed"]) == ("partial", 3)


def test_recent_stage_reports_window_deferral(tmp_path: Path) -> None:
    """2026-11-26 e2e: 해석 시간대 밖이라 미룬 해석이 이유 없이 "대기 · 아직 실행하지 않음"으로만 보였다."""
    import json

    from mailmgr.app.build.api import stage_progress

    with closing(open_store(tmp_path)) as store:
        bid = enqueue(store, "initial", steps=[("interpretation.recent", {})])
        with store.batch() as conn:
            job = conn.execute(
                "INSERT INTO job(kind,state,progress_done,created_at)"
                " VALUES ('interpretation.recent','done',0,'2026-11-26')"
            )
            conn.execute(
                "UPDATE build_step SET job_id=?,result=? WHERE build_id=?",
                (job.lastrowid, json.dumps({"deferred": True}), bid),
            )
            conn.execute("UPDATE build SET state='done' WHERE id=?", (bid,))
        rows = {r["kind"]: r for r in stage_progress(store.writer, bid)}
        assert rows["interpretation.recent"]["deferred"] is True
        assert rows["search.index"]["deferred"] is False


def test_capture_rows_count_rest_capture_before_pipeline(tmp_path: Path) -> None:
    """2026-12-03 사용자 보고: 처음 가져오기의 나머지 원본 가져오기 동안 표의 수가 늘지 않았다.

    표가 처리 단계만 보여 PST 가져오기·Outlook 전체 읽기의 진행이 어디에도 없었다.
    """
    from mailmgr.app.build.api import stage_progress

    with closing(open_store(tmp_path)) as store:
        # 가져오기 단계를 한 번도 돌리지 않은 저장소는 처리 단계 줄만 보인다.
        bid = enqueue(store, "retry", steps=[("search.index", {})])
        assert [r["kind"] for r in stage_progress(store.writer, bid)] == list(PIPELINE)
        with store.batch() as conn:
            conn.execute("UPDATE build SET state='done' WHERE id=?", (bid,))
        rest = enqueue(
            store,
            "initial",
            steps=[
                ("ingestion.pst_capture", {"source_id": 1}),
                ("ingestion.pst_capture", {"source_id": 2}),
            ],
        )
        with store.batch() as conn:
            step = conn.execute("SELECT id FROM build_step WHERE build_id=? ORDER BY seq", (rest,)).fetchone()
            job = conn.execute(
                "INSERT INTO job(kind,state,progress_done,progress_total,created_at,started_at)"
                " VALUES ('ingestion.pst_capture','running',340,885,'2026-12-03','2026-12-03')"
            )
            conn.execute("UPDATE build_step SET job_id=? WHERE id=?", (job.lastrowid, step[0]))
            conn.execute("UPDATE build SET state='running' WHERE id=?", (rest,))
        rows = stage_progress(store.writer, rest)
        assert [r["kind"] for r in rows] == ["ingestion.pst_capture", *PIPELINE]
        assert (rows[0]["state"], rows[0]["processed"], rows[0]["cumulative"]) == ("running", 340, 340)
        assert rows[0]["last_at"] == "2026-12-03"
