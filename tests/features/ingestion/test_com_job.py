"""COM 수집 작업과 동기화 흐름. 실제 Outlook 대신 같은 모양의 가짜 메일함을 쓴다."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from mailmgr.core.jobs import JobRunner, JobState
from mailmgr.core.outlook import OutlookUnavailableError
from mailmgr.core.store import CORE_MIGRATIONS, Store
from mailmgr.features.ingestion.adapters.outlook_com import ComFolder
from mailmgr.features.ingestion.capture import Captured, CopyRef, copy_ref_from_bag
from mailmgr.features.ingestion.com_job import COM_CAPTURE, ComCaptureJob, register_outlook, sync_outlook
from mailmgr.features.ingestion.domain.props import MessageBag
from mailmgr.features.ingestion.pst_job import PST_CAPTURE
from mailmgr.features.ingestion.schema import INGESTION_MIGRATIONS

from .synth import mail

INBOX = ComFolder("EID-INBOX", "STORE-1", "\\\\나\\받은 편지함")
PARK = ("박지훈", "park@example.test")
KIM = ("김도윤", "kim@example.test")


class FakeMailbox:
    def __init__(self) -> None:
        self.items: dict[str, list[tuple[CopyRef, MessageBag]]] = {INBOX.entry_id: []}
        self.fetched: list[str] = []
        self.since: list[datetime | None] = []

    def add(self, key: str, minutes: int) -> None:
        bag = mail(key, subject=f"메일 {key}", sender=PARK, to=[KIM], minutes=minutes, html=f"<p>{key}</p>")
        self.items[INBOX.entry_id].append((copy_ref_from_bag(bag, f"EID-{key}"), bag))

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
