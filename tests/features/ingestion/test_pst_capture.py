from __future__ import annotations

import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from mailmgr.app.assembly import MIGRATIONS
from mailmgr.app.config import Settings
from mailmgr.app.server import create_app
from mailmgr.core.jobs import JobRunner, JobState
from mailmgr.core.store import Store
from mailmgr.features.ingestion.adapters.pst import PstLockedError
from mailmgr.features.ingestion.pst_job import PST_CAPTURE, PstCaptureJob, register_pst


def _count(store: Store, sql: str) -> int:
    return int(store.writer.execute(sql).fetchone()[0])


def _load(store: Store, pst: Path, *, max_batches: int | None = None) -> tuple[int, JobState]:
    with store.batch() as conn:
        source_id = register_pst(conn, pst)
    handler = PstCaptureJob(store.blobs)
    runner = JobRunner(store, {PST_CAPTURE: handler})
    job = runner.submit(PST_CAPTURE, {"source_id": source_id})
    state = runner.run(job, max_batches=max_batches)
    handler.close()
    return job, state


def test_sample_pst_loads_all_mails(store: Store, sample_pst: Path) -> None:
    _, state = _load(store, sample_pst)
    assert state == JobState.DONE
    assert _count(store, "SELECT COUNT(*) FROM job_failure") == 0
    assert _count(store, "SELECT COUNT(*) FROM mail") == 296
    assert _count(store, "SELECT COUNT(*) FROM mail_copy") == 296
    assert _count(store, "SELECT COUNT(*) FROM mail WHERE search_key IS NULL") == 0
    assert _count(store, "SELECT COUNT(*) FROM event WHERE type = 'mail.captured'") == 296
    folders = {r[0] for r in store.writer.execute("SELECT path FROM folder")}
    assert {"받은 편지함", "보낸 편지함"} <= folders


def test_reload_is_idempotent(store: Store, sample_pst: Path) -> None:
    _load(store, sample_pst)
    blobs = sum(1 for p in store.blobs.root.rglob("*") if p.is_file())
    _load(store, sample_pst)
    assert _count(store, "SELECT COUNT(*) FROM mail") == 296
    assert _count(store, "SELECT COUNT(*) FROM mail_copy") == 296
    assert _count(store, "SELECT COUNT(*) FROM raw_object") == 296
    assert sum(1 for p in store.blobs.root.rglob("*") if p.is_file()) == blobs
    assert _count(store, "SELECT COUNT(*) FROM mail_copy WHERE status != 'present'") == 0


def test_retry_reads_only_failed_positions(
    store: Store, sample_pst: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = PstCaptureJob._one
    refs: list[int] = []

    def fail_one(*args: object) -> None:
        if not refs:
            refs.append(1)
            raise ValueError("손상된 항목")
        original(*args)

    monkeypatch.setattr(PstCaptureJob, "_one", staticmethod(fail_one))
    job, state = _load(store, sample_pst)
    assert state == JobState.DONE
    assert _count(store, "SELECT COUNT(*) FROM mail") == 295
    monkeypatch.setattr(PstCaptureJob, "_one", staticmethod(original))
    source_id = store.writer.execute("SELECT id FROM source").fetchone()[0]
    handler = PstCaptureJob(store.blobs)
    runner = JobRunner(store, {PST_CAPTURE: handler})
    retry_id = runner.submit(PST_CAPTURE, {"source_id": source_id, "retry_failed": True, "retry_job_id": job})
    assert runner.run(retry_id) == JobState.DONE
    assert _count(store, "SELECT COUNT(*) FROM mail") == 296
    assert store.writer.execute("SELECT progress_done FROM job WHERE id=?", (retry_id,)).fetchone()[0] == 1
    assert _count(store, "SELECT COUNT(*) FROM job_failure WHERE resolved=0") == 0


@pytest.mark.slow
def test_source_api_duplicate_and_unregister_keep_mail_and_index(
    store: Store,
    sample_pst: Path,
    tmp_path: Path,
) -> None:
    store.migrate(MIGRATIONS)
    _load(store, sample_pst)
    renamed = tmp_path / "renamed.pst"
    shutil.copyfile(sample_pst, renamed)
    with store.batch() as conn:
        conn.execute("INSERT INTO mail_fts(rowid,subject) VALUES (1,'남길 색인')")
    settings = Settings(data_dir=store.data_dir, web_dist=tmp_path / "no-web")
    with TestClient(create_app(settings), base_url="http://127.0.0.1:8765") as client:
        added = client.post("/api/sources/pst", json={"paths": [str(sample_pst), str(renamed)]})
        assert [item["status"] for item in added.json()["items"]] == ["exists", "exists"]
        sources = client.get("/api/sources").json()["items"]
        assert len(sources) == 1 and sources[0]["mail_count"] == 296
        assert client.post(f"/api/sources/{sources[0]['id']}/unregister").status_code == 200
        assert client.get("/api/sources").json()["items"][0]["status"] == "unregistered"
        assert _count(store, "SELECT COUNT(*) FROM mail") == 296
        assert _count(store, "SELECT COUNT(*) FROM mail_fts") == 1


def test_resume_after_interruption(store: Store, sample_pst: Path) -> None:
    with store.batch() as conn:
        source_id = register_pst(conn, sample_pst)
    first = PstCaptureJob(store.blobs, batch_size=40)
    runner = JobRunner(store, {PST_CAPTURE: first})
    job = runner.submit(PST_CAPTURE, {"source_id": source_id})
    assert runner.run(job, max_batches=2) == JobState.RUNNING
    first.close()
    assert _count(store, "SELECT COUNT(*) FROM mail") == 80
    second = PstCaptureJob(store.blobs, batch_size=40)  # 새 프로세스처럼 새 처리기로 이어 한다
    assert JobRunner(store, {PST_CAPTURE: second}).run(job) == JobState.DONE
    assert _count(store, "SELECT COUNT(*) FROM mail") == 296
    assert _count(store, "SELECT COUNT(DISTINCT search_key) FROM mail") == 296


def test_pst_locked_after_registration_stays_pending(
    store: Store, sample_pst: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with store.batch() as conn:
        sid = register_pst(conn, sample_pst)
    handler = PstCaptureJob(store.blobs)

    def locked(*args: object) -> None:
        raise PstLockedError("잠김")

    monkeypatch.setattr(handler, "_open", locked)
    runner = JobRunner(store, {PST_CAPTURE: handler})
    assert runner.run(runner.submit(PST_CAPTURE, {"source_id": sid})) == JobState.FAILED
    assert (
        store.writer.execute("SELECT status FROM source WHERE id=?", (sid,)).fetchone()[0] == "pending_locked"
    )


def test_pst_process_death_rolls_back_batch_and_resumes_without_reprocessing(
    store: Store, sample_pst: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """초기 구축 수용 기준: PST 적재 중 강제 종료 뒤 빠짐·중복·기처리 메일 재처리 없이 이어간다."""
    script = textwrap.dedent(
        f"""
        import os
        from pathlib import Path
        from mailmgr.core.store import Store
        from mailmgr.core.jobs import JobRunner
        from mailmgr.features.ingestion.pst_job import PST_CAPTURE, PstCaptureJob, register_pst

        class Interrupted(PstCaptureJob):
            batches = 0
            def run_batch(self, ctx, cursor):
                result = super().run_batch(ctx, cursor)
                self.batches += 1
                if self.batches == 3:
                    os._exit(23)
                return result

        store = Store(Path({str(store.data_dir)!r}))
        with store.batch() as conn:
            sid = register_pst(conn, Path({str(sample_pst)!r}))
        runner = JobRunner(store, {{PST_CAPTURE: Interrupted(store.blobs, batch_size=40)}})
        runner.run(runner.submit(PST_CAPTURE, {{"source_id": sid}}))
        """
    )
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=False, timeout=60
    )
    assert result.returncode == 23, result.stderr
    assert _count(store, "SELECT COUNT(*) FROM mail") == 80
    committed = {r[0] for r in store.writer.execute("SELECT nid FROM mail_copy")}
    fetched: list[int] = []
    original = PstCaptureJob._one

    def record(cap, scan, reader, nid, folder_id, index, *rest):  # type: ignore[no-untyped-def]
        _, msg = next(reader.messages(nid, index))
        fetched.append(msg.identifier)
        original(cap, scan, reader, nid, folder_id, index, *rest)

    monkeypatch.setattr(PstCaptureJob, "_one", staticmethod(record))
    handler = PstCaptureJob(store.blobs, batch_size=40)
    jid = store.writer.execute("SELECT id FROM job").fetchone()[0]
    assert JobRunner(store, {PST_CAPTURE: handler}).run(jid) == JobState.DONE
    assert len(fetched) == 216 and not committed.intersection(fetched)
    assert _count(store, "SELECT COUNT(*) FROM mail") == 296
    assert _count(store, "SELECT COUNT(DISTINCT search_key) FROM mail") == 296
    assert _count(store, "SELECT COUNT(*) FROM mail_copy") == 296
    assert _count(store, "SELECT COUNT(*) FROM event WHERE type='mail.captured'") == 296
    assert _count(store, "SELECT COUNT(*) FROM job_failure") == 0


def test_corrupt_pst_item_is_visible_in_build_failure_api(
    store: Store, sample_pst: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """초기 구축 수용 기준: 손상 메일 외에는 적재되고 실패한 메일 목록을 표시한다."""
    from mailmgr.app.build.worker import enqueue

    store.migrate(MIGRATIONS)
    original = PstCaptureJob._one
    calls = 0

    def fail_one(*args: object) -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise ValueError("손상된 합성 메일")
        original(*args)

    monkeypatch.setattr(PstCaptureJob, "_one", staticmethod(fail_one))
    jid, state = _load(store, sample_pst)
    assert state == JobState.DONE and _count(store, "SELECT COUNT(*) FROM mail") == 295
    bid = enqueue(store, "initial", steps=[(PST_CAPTURE, {})])
    with store.batch() as conn:
        conn.execute("UPDATE build_step SET job_id=? WHERE build_id=?", (jid, bid))
        conn.execute("UPDATE build SET state='done' WHERE id=?", (bid,))
    with TestClient(
        create_app(Settings(data_dir=store.data_dir, web_dist=tmp_path / "no-web")),
        base_url="http://127.0.0.1:8765",
    ) as client:
        failures = client.get(f"/api/builds/{bid}/failures").json()["items"]
        assert len(failures) == 1
        assert failures[0]["stage"] == "capture"
        assert failures[0]["item_ref"].startswith("pst:")
