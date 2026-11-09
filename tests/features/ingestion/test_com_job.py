"""COM 수집 작업과 동기화 흐름. 실제 Outlook 대신 같은 모양의 가짜 메일함을 쓴다."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from mailmgr.core.jobs import JobRunner, JobState
from mailmgr.core.outlook import OutlookUnavailableError
from mailmgr.core.store import CORE_MIGRATIONS, Store
from mailmgr.features.ingestion.adapters.outlook_com import ComFolder
from mailmgr.features.ingestion.capture import Captured, CopyRef, copy_ref_from_bag
from mailmgr.features.ingestion.com_job import COM_CAPTURE, ComCaptureJob, register_outlook, sync_outlook
from mailmgr.features.ingestion.domain.props import (
    PR_CLIENT_SUBMIT_TIME,
    PR_MESSAGE_DELIVERY_TIME,
    MessageBag,
)
from mailmgr.features.ingestion.pst_job import PST_CAPTURE
from mailmgr.features.ingestion.schema import INGESTION_MIGRATIONS

from .synth import mail, t

INBOX = ComFolder("EID-INBOX", "STORE-1", "\\\\나\\받은 편지함")
PARK = ("박지훈", "park@example.test")
KIM = ("김도윤", "kim@example.test")


class FakeMailbox:
    def __init__(self) -> None:
        self.items: dict[str, list[tuple[CopyRef, MessageBag]]] = {INBOX.entry_id: []}
        self.fetched: list[str] = []
        self.since: list[datetime | None] = []

    def add(self, key: str, minutes: int, *, categories: str | None = None) -> None:
        bag = mail(key, subject=f"메일 {key}", sender=PARK, to=[KIM], minutes=minutes, html=f"<p>{key}</p>")
        bag.props[PR_MESSAGE_DELIVERY_TIME] = bag.props[PR_CLIENT_SUBMIT_TIME]
        ref = replace(copy_ref_from_bag(bag, f"EID-{key}"), categories=categories)
        self.items[INBOX.entry_id].append((ref, bag))

    def remove(self, key: str) -> None:
        self.items[INBOX.entry_id] = [x for x in self.items[INBOX.entry_id] if x[0].copy_key != f"EID-{key}"]

    def store_info(self, folder: ComFolder) -> tuple[str, str]:
        return folder.store_id, "나"

    def list_items(self, folder: ComFolder, since_utc: datetime | None) -> Iterator[CopyRef]:
        self.since.append(since_utc)
        for ref, _ in self.items[folder.entry_id]:
            yield ref

    def fetch(self, ref: CopyRef, folder: ComFolder) -> Captured:
        self.fetched.append(ref.copy_key)
        bag = next(b for r, b in self.items[folder.entry_id] if r.copy_key == ref.copy_key)
        return Captured("pst_props", bag, {})


@pytest.fixture
def env(tmp_path: Path) -> Iterator[tuple[Store, FakeMailbox, Callable[..., JobState], int]]:
    store = Store(tmp_path)
    store.migrate([*CORE_MIGRATIONS, *INGESTION_MIGRATIONS])
    box = FakeMailbox()
    with store.batch() as conn:
        source_id = register_outlook(conn, box, [INBOX])
    closed: list[bool] = []

    def run(mode: str = "incremental", **params: object) -> JobState:
        handler = ComCaptureJob(
            store.blobs,
            lambda: (box, lambda: closed.append(True)),
            pause=0,
            now=lambda: datetime(2026, 3, 10, tzinfo=UTC),
        )
        runner = JobRunner(store, {COM_CAPTURE: handler})
        return runner.run(runner.submit(COM_CAPTURE, {"source_id": source_id, "mode": mode, **params}))

    yield store, box, run, source_id
    store.close()


def _count(store: Store, sql: str) -> int:
    return int(store.writer.execute(sql).fetchone()[0])


def test_fetch_limit_defers_rest_and_keeps_sync_time(
    env: tuple[Store, FakeMailbox, Callable[..., JobState], int],
) -> None:
    store, box, run, _ = env
    for i in range(5):
        box.add(f"k{i}", i)
    assert run(fetch_limit=2) == JobState.DONE
    assert len(box.fetched) == 2
    assert _count(store, "SELECT COUNT(*) FROM mail") == 2
    assert (
        store.writer.execute("SELECT last_sync_utc FROM folder").fetchone()[0] is None
    )  # 다 못 했으니 그대로
    assert run(fetch_limit=10) == JobState.DONE
    assert _count(store, "SELECT COUNT(*) FROM mail") == 5
    assert len(box.fetched) == 5  # 이미 받은 메일은 다시 가져오지 않는다
    assert store.writer.execute("SELECT last_sync_utc FROM folder").fetchone()[0] == "2026-03-10T00:00:00Z"
    run()
    assert box.since[-1] == datetime(2026, 3, 9, 23, 58, tzinfo=UTC)  # 마지막 동기화 2분 전부터


def test_full_scan_marks_removed_copies(env: tuple[Store, FakeMailbox, Callable[..., JobState], int]) -> None:
    store, box, run, _ = env
    box.add("a", 0)
    box.add("b", 1)
    run("full")
    box.remove("b")
    run("incremental")  # 증분은 사라짐을 판단하지 않는다
    assert _count(store, "SELECT COUNT(*) FROM mail_copy WHERE status = 'present'") == 2
    run("full")
    assert _count(store, "SELECT COUNT(*) FROM mail_copy WHERE status = 'removed_from_mailbox'") == 1
    assert _count(store, "SELECT COUNT(*) FROM mail") == 2  # 메일은 남아 계속 검색된다


def _statuses(store: Store) -> dict[str, str]:
    return dict(store.writer.execute("SELECT copy_key, status FROM mail_copy"))


def test_full_scan_distinguishes_offline_window_and_restores_copies(
    env: tuple[Store, FakeMailbox, Callable[..., JobState], int],
) -> None:
    store, box, run, _ = env
    for month in range(1, 7):
        box.add(str(month), month)
        ref, bag = box.items[INBOX.entry_id][-1]
        received = datetime(2026, month, 1, tzinfo=UTC)
        bag.props[PR_MESSAGE_DELIVERY_TIME] = t(received)
        box.items[INBOX.entry_id][-1] = (replace(ref, received_at=f"2026-{month:02d}-01T00:00:00Z"), bag)
    assert run("full") == JobState.DONE
    original = box.items[INBOX.entry_id].copy()
    for month in (1, 2, 3, 5):
        box.remove(str(month))
    assert run("incremental") == JobState.DONE
    assert set(_statuses(store).values()) == {"present"}
    assert run("full") == JobState.DONE
    assert _statuses(store) == {
        "EID-1": "outside_offline_window",
        "EID-2": "outside_offline_window",
        "EID-3": "outside_offline_window",
        "EID-4": "present",
        "EID-5": "removed_from_mailbox",
        "EID-6": "present",
    }
    assert _count(store, "SELECT COUNT(*) FROM mail") == 6
    # 오프라인 경계가 지나면 이전에 사라졌던 사본도 기간 밖으로 바뀐다.
    box.remove("4")
    assert run("full") == JobState.DONE
    assert _statuses(store)["EID-5"] == "outside_offline_window"
    box.items[INBOX.entry_id] = original
    assert run("incremental") == JobState.DONE
    assert set(_statuses(store).values()) == {"present"}
    assert len(box.fetched) == 6  # 다시 보인 사본은 원본을 다시 받지 않는다.


def test_empty_folder_marks_all_unseen_copies_outside_window(
    env: tuple[Store, FakeMailbox, Callable[..., JobState], int],
) -> None:
    store, box, run, _ = env
    box.add("a", 0)
    assert run("full") == JobState.DONE
    box.remove("a")
    assert run("full") == JobState.DONE
    assert _statuses(store) == {"EID-a": "outside_offline_window"}


def test_categories_are_copy_properties_and_can_be_changed_or_cleared(
    env: tuple[Store, FakeMailbox, Callable[..., JobState], int],
) -> None:
    store, box, run, _ = env
    box.add("a", 0, categories="프로젝트, 긴급")
    assert run("full") == JobState.DONE
    assert store.writer.execute("SELECT categories FROM mail_copy").fetchone()[0] == "프로젝트, 긴급"
    for categories in ("확인 완료", None):
        ref, bag = box.items[INBOX.entry_id][0]
        # 목록 정보만 달라도 갱신하며, 범주 삭제(None)도 저장한다.
        box.items[INBOX.entry_id][0] = (replace(ref, categories=categories), bag)
        assert run("incremental") == JobState.DONE
        assert store.writer.execute("SELECT categories FROM mail_copy").fetchone()[0] == categories
    assert len(box.fetched) == 1
    ref, bag = box.items[INBOX.entry_id][0]
    box.items[INBOX.entry_id][0] = (
        replace(ref, last_modified="2026-03-03T00:00:00Z", categories="수정 후 범주"),
        bag,
    )
    assert run("incremental") == JobState.DONE
    assert store.writer.execute("SELECT categories FROM mail_copy").fetchone()[0] == "수정 후 범주"
    assert len(box.fetched) == 2


@pytest.mark.parametrize("destination_first", [False, True])
def test_move_wins_before_missing_copy_classification(
    env: tuple[Store, FakeMailbox, Callable[..., JobState], int],
    destination_first: bool,
) -> None:
    store, box, run, source_id = env
    archive = ComFolder("EID-ARCHIVE", INBOX.store_id, "보관")
    box.items[archive.entry_id] = []
    with store.batch() as conn:
        register_outlook(conn, box, [INBOX, archive])
        if destination_first:
            conn.execute("UPDATE folder SET id=100 WHERE folder_key=?", (INBOX.entry_id,))
    box.add("move", 0, categories="이동 범주")
    assert run("full") == JobState.DONE
    original_id = store.writer.execute("SELECT id FROM mail_copy").fetchone()[0]
    ref, bag = box.items[INBOX.entry_id].pop()
    box.items[archive.entry_id].append(
        (replace(ref, copy_key="MOVED", entry_id="MOVED", categories="옮긴 범주"), bag)
    )
    before = _count(store, "SELECT COUNT(*) FROM event WHERE type='copy.changed'")
    assert run("full") == JobState.DONE
    rows = store.writer.execute("SELECT id, copy_key, status, categories FROM mail_copy").fetchall()
    assert [tuple(row) for row in rows] == [(original_id, "MOVED", "present", "옮긴 범주")]
    assert (
        store.writer.execute(
            "SELECT f.folder_key FROM mail_copy c JOIN folder f ON f.id=c.folder_id WHERE c.source_id=?",
            (source_id,),
        ).fetchone()[0]
        == archive.entry_id
    )
    assert _count(store, "SELECT COUNT(*) FROM event WHERE type='copy.changed'") - before == 1


def test_incomplete_full_scan_does_not_mark_missing_copies(
    env: tuple[Store, FakeMailbox, Callable[..., JobState], int],
) -> None:
    store, box, run, _ = env
    box.add("old", 0)
    assert run("full") == JobState.DONE
    box.remove("old")
    box.add("new", 10)
    assert run("full", fetch_limit=0) == JobState.DONE
    assert _statuses(store) == {"EID-old": "present"}


def test_pst_source_does_not_use_offline_window(
    env: tuple[Store, FakeMailbox, Callable[..., JobState], int],
) -> None:
    store, box, run, source_id = env
    store.writer.execute("UPDATE source SET kind='pst' WHERE id=?", (source_id,))
    box.add("old", 0)
    assert run("full") == JobState.DONE
    box.remove("old")
    assert run("full") == JobState.DONE
    assert _statuses(store) == {"EID-old": "removed_from_mailbox"}


def test_window_uses_whole_list_including_purged_mail(
    env: tuple[Store, FakeMailbox, Callable[..., JobState], int],
) -> None:
    store, box, run, _ = env
    box.add("missing", 5)
    box.add("recent", 10)
    assert run("full") == JobState.DONE
    box.remove("missing")
    box.add("purged", 0)
    ref, _ = box.items[INBOX.entry_id][-1]
    store.writer.execute(
        "INSERT INTO purge_tombstone(search_key,purged_at) VALUES(?,'2026-01-01T00:00:00Z')",
        (ref.search_key,),
    )
    assert run("full") == JobState.DONE
    assert _statuses(store)["EID-missing"] == "removed_from_mailbox"
    assert "EID-purged" not in _statuses(store)


def test_same_received_time_as_boundary_is_removed_and_scan_is_idempotent(
    env: tuple[Store, FakeMailbox, Callable[..., JobState], int],
) -> None:
    store, box, run, _ = env
    box.add("missing", 0)
    box.add("boundary", 0)
    assert run("full") == JobState.DONE
    box.remove("missing")
    assert run("full") == JobState.DONE
    assert _statuses(store)["EID-missing"] == "removed_from_mailbox"
    events = _count(store, "SELECT COUNT(*) FROM event")
    assert run("full") == JobState.DONE
    assert _count(store, "SELECT COUNT(*) FROM event") == events


class _Conn:
    def __init__(self, box: FakeMailbox) -> None:
        self.box = box
        self.closed = False

    def mailbox(self) -> FakeMailbox:
        return self.box

    def close(self) -> None:
        self.closed = True


def test_sync_rules_skip_retry_and_fallback(tmp_path: Path) -> None:
    store = Store(tmp_path)
    store.migrate([*CORE_MIGRATIONS, *INGESTION_MIGRATIONS])
    box = FakeMailbox()
    with store.batch() as conn:
        source_id = register_outlook(conn, box, [INBOX])
    pst_runs: list[int] = []

    class FakePst:
        kind = PST_CAPTURE

        def run_batch(self, ctx, cursor):  # type: ignore[no-untyped-def]
            from mailmgr.core.jobs import BatchResult

            pst_runs.append(int(ctx.params["source_id"]))
            return BatchResult(cursor=None, processed=0, done=True)

    runner = JobRunner(
        store,
        {
            COM_CAPTURE: ComCaptureJob(store.blobs, lambda: (box, lambda: None), pause=0),
            PST_CAPTURE: FakePst(),
        },
    )
    attempts: list[bool] = []
    sleeps: list[float] = []

    def down(launch: bool) -> _Conn:
        attempts.append(launch)
        raise OutlookUnavailableError("꺼짐")

    # 1시간 작업: 꺼져 있으면 띄우지 않고 건너뛴다
    r = sync_outlook(store, runner, source_id=source_id, mode="incremental", allow_launch=False, connect=down)
    assert (r.path, attempts) == ("skipped", [False])
    # 02:00 작업: 15분 간격 4회 시도 뒤 PST로 대체
    attempts.clear()
    r = sync_outlook(
        store,
        runner,
        source_id=source_id,
        mode="full",
        allow_launch=True,
        connect=down,
        fallback_pst_sources=[7],
        sleep=sleeps.append,
    )
    assert (r.path, attempts, sleeps, pst_runs) == ("pst_fallback", [True] * 4, [900.0] * 3, [7])
    # 연결되면 COM으로 수집하고 세션을 닫는다
    box.add("z", 0)
    conn_obj = _Conn(box)
    r = sync_outlook(
        store,
        runner,
        source_id=source_id,
        mode="incremental",
        allow_launch=False,
        connect=lambda launch: conn_obj,
    )
    assert (r.path, r.state, conn_obj.closed) == ("com", JobState.DONE, True)
    assert _count(store, "SELECT COUNT(*) FROM mail") == 1
    store.close()


def _chunked(store: Store, box: FakeMailbox) -> tuple[JobRunner, ComCaptureJob]:
    handler = ComCaptureJob(
        store.blobs,
        lambda: (box, lambda: None),
        pause=0,
        now=lambda: datetime(2026, 3, 10, tzinfo=UTC),
        chunk=2,
    )
    return JobRunner(store, {COM_CAPTURE: handler}), handler


def test_large_folder_is_processed_in_chunks_with_progress(
    env: tuple[Store, FakeMailbox, Callable[..., JobState], int],
) -> None:
    store, box, _, source_id = env
    for i in range(5):
        box.add(f"k{i}", i)
    runner, _ = _chunked(store, box)
    jid = runner.submit(COM_CAPTURE, {"source_id": source_id, "mode": "full"})
    assert runner.run(jid, max_batches=1) == JobState.RUNNING
    # 큰 폴더도 묶음마다 진행 숫자가 오른다(처음에는 폴더 하나가 묶음 하나라 0에 머물렀다).
    assert store.writer.execute("SELECT progress_done FROM job WHERE id=?", (jid,)).fetchone()[0] == 2
    assert _count(store, "SELECT COUNT(*) FROM mail") == 2
    assert runner.run(jid) == JobState.DONE
    assert store.writer.execute("SELECT progress_done FROM job WHERE id=?", (jid,)).fetchone()[0] == 5
    assert _count(store, "SELECT COUNT(*) FROM mail") == 5
    assert store.writer.execute("SELECT last_sync_utc FROM folder").fetchone()[0] == "2026-03-10T00:00:00Z"


def test_restart_mid_folder_resumes_without_marking_folder_complete(
    env: tuple[Store, FakeMailbox, Callable[..., JobState], int],
) -> None:
    store, box, run, source_id = env
    for i in range(5):
        box.add(f"k{i}", i)
    run("full")  # 모두 알고 있는 상태
    box.remove("k4")
    for i in range(5, 9):
        box.add(f"k{i}", i)
    runner, _ = _chunked(store, box)
    jid = runner.submit(COM_CAPTURE, {"source_id": source_id, "mode": "full"})
    assert runner.run(jid, max_batches=1) == JobState.RUNNING
    # 프로세스가 다시 시작된 것처럼 새 작업 객체가 목록을 새로 받아 저장된 위치부터 잇는다.
    runner, _ = _chunked(store, box)
    assert runner.run(jid) == JobState.DONE
    assert _count(store, "SELECT COUNT(*) FROM mail") == 9  # 빠지거나 겹치지 않는다
    assert len(box.fetched) == len(set(box.fetched))
    # 목록을 다시 받은 폴더는 이번 실행에서 완료로 치지 않으므로 사라짐 판단도 미룬다.
    assert _count(store, "SELECT COUNT(*) FROM mail_copy WHERE status != 'present'") == 0
    run("full")
    assert _count(store, "SELECT COUNT(*) FROM mail_copy WHERE status = 'removed_from_mailbox'") == 1
