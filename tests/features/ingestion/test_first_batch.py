"""첫 배치 가져오기: 날짜만 훑어 최신 N통만 본문까지 가져온다(수집 설계 "첫 배치 가져오기")."""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from pathlib import Path

import pytest

from mailmgr.core.config.start_date import load_cutoff, save_start_date
from mailmgr.core.jobs import JobRunner, JobState
from mailmgr.core.store import CORE_MIGRATIONS, Store
from mailmgr.features.ingestion.adapters.pst import PstLockedError
from mailmgr.features.ingestion.com_job import COM_CAPTURE, ComCaptureJob, register_outlook
from mailmgr.features.ingestion.first_batch import FIRST_BATCH, FirstBatchJob
from mailmgr.features.ingestion.pst_job import PST_CAPTURE, PstCaptureJob, register_pst
from mailmgr.features.ingestion.schema import INGESTION_MIGRATIONS

from .test_capture_start_date import CUTOFF, INBOX, FakeMailbox

TOP = "SELECT COALESCE(received_at,sent_at) FROM mail WHERE embedded_in_attachment_id IS NULL"


def _stamps(store: Store) -> list[str]:
    return sorted((str(r[0]) for r in store.writer.execute(TOP) if r[0]), reverse=True)


def _fresh(tmp_path: Path, name: str) -> Store:
    s = Store(tmp_path / name)
    s.migrate([*CORE_MIGRATIONS, *INGESTION_MIGRATIONS])
    return s


def _first(
    store: Store, size: int, *, cutoff: str | None = None, box: FakeMailbox | None = None, **kw: object
) -> FirstBatchJob:
    handler = FirstBatchJob(
        store.blobs,
        lambda: (box, lambda: None),
        cutoff=lambda: cutoff,
        **kw,  # type: ignore[arg-type]
    )
    runner = JobRunner(store, {FIRST_BATCH: handler})
    assert runner.run(runner.submit(FIRST_BATCH, {"size": size})) == JobState.DONE
    handler.close()
    return handler


def _full_pst(store: Store, pst: Path) -> None:
    with store.batch() as conn:
        sid = register_pst(conn, pst)
    handler = PstCaptureJob(store.blobs)
    runner = JobRunner(store, {PST_CAPTURE: handler})
    assert runner.run(runner.submit(PST_CAPTURE, {"source_id": sid})) == JobState.DONE
    handler.close()


def test_pst_first_batch_reads_only_newest_mails(tmp_path: Path, sample_pst: Path) -> None:
    full = _fresh(tmp_path, "full")
    first = _fresh(tmp_path, "first")
    try:
        _full_pst(full, sample_pst)
        with first.batch() as conn:
            register_pst(conn, sample_pst)
        _first(first, 5)
        assert _stamps(first) == _stamps(full)[:5]
        assert int(first.writer.execute("SELECT COUNT(*) FROM job_failure").fetchone()[0]) == 0
    finally:
        full.close()
        first.close()


def test_pst_first_batch_then_rest_matches_full_load(tmp_path: Path, sample_pst: Path) -> None:
    full = _fresh(tmp_path, "full")
    first = _fresh(tmp_path, "first")
    try:
        _full_pst(full, sample_pst)
        with first.batch() as conn:
            register_pst(conn, sample_pst)
        _first(first, 5)
        _full_pst(first, sample_pst)
        query = "SELECT COUNT(*) FROM mail"
        assert first.writer.execute(query).fetchone()[0] == full.writer.execute(query).fetchone()[0]
        copies = "SELECT COUNT(*) FROM mail_copy"
        assert first.writer.execute(copies).fetchone()[0] == full.writer.execute(copies).fetchone()[0]
    finally:
        full.close()
        first.close()


def test_pst_first_batch_respects_start_date(tmp_path: Path, sample_pst: Path) -> None:
    full = _fresh(tmp_path, "full")
    first = _fresh(tmp_path, "first")
    try:
        _full_pst(full, sample_pst)
        cutoff = _stamps(full)[2]  # 기간 안 메일이 3통이 되는 경계
        with first.batch() as conn:
            register_pst(conn, sample_pst)
        _first(first, 50, cutoff=cutoff)
        assert _stamps(first) == [s for s in _stamps(full) if s >= cutoff]
    finally:
        full.close()
        first.close()


def test_outlook_first_batch_takes_newest_in_range(store: Store) -> None:
    box = FakeMailbox({"old": 1, "new": 20, "undated": None, "newer": 30, "newest": 40})
    with store.batch() as conn:
        register_outlook(conn, box, [INBOX])
    _first(store, 2, cutoff=CUTOFF, box=box)
    assert box.fetched == ["EID-newest", "EID-newer"]
    # 동기화 시각을 올리지 않아 다음 Outlook 읽기가 나머지를 가져온다.
    assert store.writer.execute("SELECT last_sync_utc FROM folder").fetchone()[0] is None
    sid = int(store.writer.execute("SELECT id FROM source").fetchone()[0])
    handler = ComCaptureJob(store.blobs, lambda: (box, lambda: None), pause=0, cutoff=lambda: CUTOFF)
    runner = JobRunner(store, {COM_CAPTURE: handler})
    assert runner.run(runner.submit(COM_CAPTURE, {"source_id": sid, "mode": "full"})) == JobState.DONE
    assert box.fetched == ["EID-newest", "EID-newer", "EID-new"]


def test_first_batch_rechecks_saved_start_date_after_candidate_selection(store: Store) -> None:
    box = FakeMailbox({"old": 1, "new": 20, "undated": None})
    with store.batch() as conn:
        register_outlook(conn, box, [INBOX])
    handler = FirstBatchJob(
        store.blobs, lambda: (box, lambda: None), cutoff=lambda: load_cutoff(store.config)
    )
    runner = JobRunner(store, {FIRST_BATCH: handler})
    jid = runner.submit(FIRST_BATCH, {"size": 200})
    assert runner.run(jid, max_batches=1) == JobState.RUNNING
    assert box.fetched == []

    save_start_date(store.config, date(2026, 3, 12))

    assert runner.run(jid) == JobState.DONE
    assert box.fetched == ["EID-new"]
    assert store.writer.execute("SELECT COUNT(*) FROM raw_object").fetchone()[0] == 1


def test_mixed_sources_pick_global_newest(tmp_path: Path, sample_pst: Path) -> None:
    full = _fresh(tmp_path, "full")
    try:
        _full_pst(full, sample_pst)
        pst_stamps = _stamps(full)
    finally:
        full.close()
    store = _fresh(tmp_path, "mixed")
    try:
        # 샘플 PST의 가장 최신 메일 바로 앞뒤에 Outlook 메일을 하나씩 둔다.
        box = FakeMailbox({"a": 1, "b": 2})
        stamps = ["9999-01-01T00:00:00Z", "0001-01-01T00:00:00Z"]
        box.items = [
            (replace(r, received_at=at), bag) for (r, bag), at in zip(box.items, stamps, strict=True)
        ]
        with store.batch() as conn:
            register_pst(conn, sample_pst)
            register_outlook(conn, box, [INBOX])
        _first(store, 3, box=box)
        assert box.fetched == ["EID-a"]
        assert len(_stamps(store)) == 3
        pst_taken = store.writer.execute(
            "SELECT COUNT(*) FROM mail_copy c JOIN source s ON s.id=c.source_id WHERE s.kind='pst'"
        ).fetchone()[0]
        assert pst_taken == 2
        assert set(pst_stamps[:2]) <= set(_stamps(store))
    finally:
        store.close()


def test_locked_pst_is_skipped_and_marked_pending(store: Store, tmp_path: Path) -> None:
    box = FakeMailbox({"new": 20})
    with store.batch() as conn:
        conn.execute(
            "INSERT INTO source (kind, path, store_record_key, display_name) VALUES ('pst', ?, 'K', 'x.pst')",
            (str(tmp_path / "x.pst"),),
        )
        register_outlook(conn, box, [INBOX])

    def locked(path: Path) -> object:
        raise PstLockedError(str(path))

    _first(store, 5, box=box, open_pst=locked)
    assert box.fetched == ["EID-new"]
    status = store.writer.execute("SELECT status FROM source WHERE kind='pst'").fetchone()[0]
    assert status == "pending_locked"


def test_missing_pst_does_not_stop_first_batch(store: Store, tmp_path: Path) -> None:
    box = FakeMailbox({"new": 20})
    with store.batch() as conn:
        conn.execute(
            "INSERT INTO source (kind, path, store_record_key, display_name) VALUES ('pst', ?, 'K', 'x.pst')",
            (str(tmp_path / "gone.pst"),),
        )
        register_outlook(conn, box, [INBOX])

    def missing(path: Path) -> object:
        raise FileNotFoundError(str(path))

    _first(store, 5, box=box, open_pst=missing)
    assert box.fetched == ["EID-new"]
    assert store.writer.execute("SELECT status FROM source WHERE kind='pst'").fetchone()[0] == "active"


def test_pause_and_resume_keep_the_same_pick(store: Store) -> None:
    box = FakeMailbox({f"m{i}": 10 + i for i in range(6)})
    with store.batch() as conn:
        register_outlook(conn, box, [INBOX])
    handler = FirstBatchJob(store.blobs, lambda: (box, lambda: None))
    runner = JobRunner(store, {FIRST_BATCH: handler})
    jid = runner.submit(FIRST_BATCH, {"size": 3})
    calls = 0

    def stop() -> bool:
        nonlocal calls
        calls += 1
        return calls > 2

    assert runner.run(jid, stop_requested=stop) == JobState.PAUSED
    assert runner.run(jid) == JobState.DONE
    handler.close()
    assert box.fetched == ["EID-m5", "EID-m4", "EID-m3"]


@pytest.mark.parametrize("size", [0])
def test_zero_size_reads_nothing(store: Store, size: int) -> None:
    box = FakeMailbox({"new": 20})
    with store.batch() as conn:
        register_outlook(conn, box, [INBOX])
    _first(store, size, box=box)
    assert box.fetched == []
