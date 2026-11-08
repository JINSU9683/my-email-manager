from __future__ import annotations

from pathlib import Path

from mailmgr.core.jobs import JobRunner, JobState
from mailmgr.core.store import Store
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
