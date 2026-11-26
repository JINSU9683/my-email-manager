"""가져오기 시작일로 PST·Outlook 읽기를 줄인다(수집 설계 "가져오기 시작일")."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime
from pathlib import Path

import pytest

from mailmgr.core.jobs import JobRunner, JobState
from mailmgr.core.store import CORE_MIGRATIONS, Store
from mailmgr.features.ingestion.adapters.outlook_com import ComFolder
from mailmgr.features.ingestion.capture import Captured, CopyRef, copy_ref_from_bag
from mailmgr.features.ingestion.com_job import COM_CAPTURE, ComCaptureJob, register_outlook
from mailmgr.features.ingestion.domain.props import (
    PR_CLIENT_SUBMIT_TIME,
    PR_MESSAGE_DELIVERY_TIME,
    MessageBag,
)
from mailmgr.features.ingestion.pst_job import PST_CAPTURE, PstCaptureJob, register_pst
from mailmgr.features.ingestion.schema import INGESTION_MIGRATIONS

from .synth import mail

PARK = ("박지훈", "park@example.test")
KIM = ("김도윤", "kim@example.test")


def _count(store: Store, sql: str, *args: object) -> int:
    return int(store.writer.execute(sql, args).fetchone()[0])


def _load_pst(store: Store, pst: Path, cutoff: str | None) -> None:
    with store.batch() as conn:
        source_id = register_pst(conn, pst)
    handler = PstCaptureJob(store.blobs, cutoff=lambda: cutoff)
    runner = JobRunner(store, {PST_CAPTURE: handler})
    assert runner.run(runner.submit(PST_CAPTURE, {"source_id": source_id})) == JobState.DONE
    handler.close()


def _middle_stamp(store: Store) -> str:
    stamps = sorted(
        r[0]
        for r in store.writer.execute(
            "SELECT COALESCE(received_at,sent_at) FROM mail WHERE embedded_in_attachment_id IS NULL"
        )
        if r[0]
    )
    return str(stamps[len(stamps) // 2])


def test_pst_skips_new_mails_before_start(tmp_path: Path, store: Store, sample_pst: Path) -> None:
    _load_pst(store, sample_pst, None)
    cutoff = _middle_stamp(store)
    expected = _count(
        store,
        "SELECT COUNT(*) FROM mail WHERE embedded_in_attachment_id IS NULL"
        " AND COALESCE(received_at,sent_at) >= ?",
        cutoff,
    )

    fresh = Store(tmp_path / "fresh")
    fresh.migrate([*CORE_MIGRATIONS, *INGESTION_MIGRATIONS])
    try:
        _load_pst(fresh, sample_pst, cutoff)
        top = "SELECT COUNT(*) FROM mail WHERE embedded_in_attachment_id IS NULL"
        assert _count(fresh, top) == expected
        assert _count(fresh, top + " AND COALESCE(received_at,sent_at) < ?", cutoff) == 0
        # 건너뛴 메일은 원본·사본·사건을 남기지 않는다.
        assert _count(fresh, "SELECT COUNT(*) FROM mail_copy") == expected
        assert _count(fresh, "SELECT COUNT(*) FROM job_failure") == 0
    finally:
        fresh.close()


def test_later_start_keeps_existing_copies_present(store: Store, sample_pst: Path) -> None:
    _load_pst(store, sample_pst, None)
    total = _count(store, "SELECT COUNT(*) FROM mail")
    _load_pst(store, sample_pst, _middle_stamp(store))
    assert _count(store, "SELECT COUNT(*) FROM mail") == total
    assert _count(store, "SELECT COUNT(*) FROM mail_copy WHERE status != 'present'") == 0


# --- Outlook(COM) -------------------------------------------------------------------------------

INBOX = ComFolder("EID-INBOX", "STORE-1", "\\나\\받은 편지함")
DAY = 24 * 60  # synth.BASE(2026-03-02 00:00 UTC)부터의 분


class FakeMailbox:
    """받은 시각을 정한 항목 목록. None이면 받은·보낸 시각이 모두 없다."""

    def __init__(self, days: dict[str, int | None]) -> None:
        self.items: list[tuple[CopyRef, MessageBag]] = []
        self.fetched: list[str] = []
        for key, day in days.items():
            bag = mail(
                key,
                subject=f"메일 {key}",
                sender=PARK,
                to=[KIM],
                minutes=(day or 0) * DAY,
                html=f"<p>{key}</p>",
            )
            if day is None:
                bag.props.pop(PR_CLIENT_SUBMIT_TIME, None)
            else:
                bag.props[PR_MESSAGE_DELIVERY_TIME] = bag.props[PR_CLIENT_SUBMIT_TIME]
            self.items.append((copy_ref_from_bag(bag, f"EID-{key}"), bag))

    def store_info(self, folder: ComFolder) -> tuple[str, str]:
        return folder.store_id, "나"

    def list_items(self, folder: ComFolder, since_utc: datetime | None) -> Iterator[CopyRef]:
        for ref, _ in self.items:
            yield ref

    def fetch(self, ref: CopyRef, folder: ComFolder) -> Captured:
        self.fetched.append(ref.copy_key)
        return Captured("pst_props", next(b for r, b in self.items if r.copy_key == ref.copy_key), {})


def _sync(store: Store, box: FakeMailbox, cutoff: str | None) -> None:
    with store.batch() as conn:
        source_id = register_outlook(conn, box, [INBOX])
    handler = ComCaptureJob(store.blobs, lambda: (box, lambda: None), pause=0, cutoff=lambda: cutoff)
    runner = JobRunner(store, {COM_CAPTURE: handler})
    assert runner.run(runner.submit(COM_CAPTURE, {"source_id": source_id, "mode": "full"})) == JobState.DONE


@pytest.fixture
def box() -> FakeMailbox:
    # 시작일 경계: BASE + 10일(2026-03-12)
    return FakeMailbox({"old": 1, "new": 20, "undated": None, "newer": 30})


CUTOFF = "2026-03-12T00:00:00Z"


def test_outlook_skips_old_and_undated_new_items(store: Store, box: FakeMailbox) -> None:
    _sync(store, box, CUTOFF)
    assert sorted(box.fetched) == ["EID-new", "EID-newer"]
    assert _count(store, "SELECT COUNT(*) FROM mail") == 2


def test_outlook_later_start_does_not_mark_old_copies_removed(store: Store, box: FakeMailbox) -> None:
    _sync(store, box, None)
    assert _count(store, "SELECT COUNT(*) FROM mail") == 4
    _sync(store, box, CUTOFF)
    assert _count(store, "SELECT COUNT(*) FROM mail") == 4
    assert _count(store, "SELECT COUNT(*) FROM mail_copy WHERE status != 'present'") == 0
