"""Outlook COM 수집 작업과 동기화 흐름(수집 설계 문서 "COM 어댑터", "Outlook 자동 실행과 대체 경로").

- 증분(`incremental`, 1시간 작업): 감시 폴더마다 마지막 동기화 2분 전부터 수정된 항목만 목록으로 받는다.
- 전체(`full`, 02:00 작업): 감시 폴더의 전체 목록을 받아 이동·사라짐까지 판단한다. 수정 시각으로는
  이동·읽음 변경이 잡히지 않기 때문이다(PoC-2).
- 부하 제한: 한 번 실행에 가져오기(`fetch`) 최대 개수(기본 200)와 항목 사이 쉼(50ms). 남은 항목은 다음
  실행으로
  넘긴다. 다 처리하지 못한 폴더는 동기화 시각을 올리지 않고, 사라짐 판단도 하지 않는다.
- 폴더 목록을 한 번 받아 200개씩 묶음으로 처리하고, 묶음마다 데이터·진행 위치·이벤트를 한 트랜잭션에
  저장한다. 다시 시작해 목록을 새로 받은 폴더는 이번 실행에서 완료로 치지 않는다.
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any, Protocol

from mailmgr.core.config.start_date import in_range
from mailmgr.core.jobs import BatchContext, BatchResult, JobRunner, JobState
from mailmgr.core.jobs.gpu import GpuInterrupted
from mailmgr.core.outlook import OutlookUnavailableError, launch_with_retries
from mailmgr.core.store import BlobStore, Store
from mailmgr.features.ingestion.adapters.outlook_com import ComFolder
from mailmgr.features.ingestion.capture import (
    Captured,
    Capturer,
    CopyRef,
    Outcome,
    Scan,
    _rowid,
    upsert_folder,
)
from mailmgr.features.ingestion.pst_job import PST_CAPTURE

COM_CAPTURE = "ingestion.com_capture"
HOURLY_FETCH_LIMIT = 200
NIGHTLY_FETCH_LIMIT = 2000
ITEM_PAUSE_S = 0.05
CHUNK_SIZE = 200  # 묶음 하나의 항목 수. 큰 폴더도 진행 숫자가 오르고 중간부터 이어 한다.
SYNC_OVERLAP = timedelta(minutes=2)  # 시계 오차·저장 지연 대비


class Mailbox(Protocol):
    def store_info(self, folder: ComFolder) -> tuple[str, str]: ...
    def list_items(self, folder: ComFolder, since_utc: datetime | None) -> Iterator[CopyRef]: ...
    def fetch(self, ref: CopyRef, folder: ComFolder) -> Captured: ...


def register_outlook(conn: sqlite3.Connection, mailbox: Mailbox, folders: Sequence[ComFolder]) -> int:
    """Outlook 메일함을 원천으로, 고른 폴더를 감시 폴더로 등록한다(초기 구축)."""
    store_id, name = mailbox.store_info(folders[0])
    row = conn.execute(
        "SELECT id FROM source WHERE kind = 'outlook' AND store_record_key = ?", (store_id,)
    ).fetchone()
    if row is None:
        cur = conn.execute(
            "INSERT INTO source (kind, store_record_key, display_name) VALUES ('outlook', ?, ?)",
            (store_id, name),
        )
        source_id = _rowid(cur)
    else:
        source_id = int(row["id"])
        conn.execute("UPDATE source SET status='active' WHERE id=?", (source_id,))
    conn.execute("UPDATE folder SET watched=0 WHERE source_id=?", (source_id,))
    for f in folders:
        upsert_folder(conn, source_id, f.entry_id, f.path)
        conn.execute(
            "UPDATE folder SET watched=1 WHERE source_id=? AND folder_key=?", (source_id, f.entry_id)
        )
    return source_id


@dataclass
class _Session:
    mailbox: Mailbox
    close: Callable[[], None]


class ComCaptureJob:
    kind = COM_CAPTURE

    def __init__(
        self,
        blobs: BlobStore,
        open_mailbox: Callable[[], tuple[Mailbox, Callable[[], None]]],
        *,
        pause: float = ITEM_PAUSE_S,
        sleep: Callable[[float], None] = time.sleep,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        chunk: int = CHUNK_SIZE,
        cutoff: Callable[[], str | None] = lambda: None,
    ) -> None:
        self.blobs = blobs
        # 가져오기 시작일 경계(UTC). 묶음마다 다시 읽는다(수집 설계 "가져오기 시작일").
        self.cutoff = cutoff
        self.chunk = chunk
        # (작업 번호, 폴더 번호, 목록 받은 시각, 목록). 폴더가 끝나거나 작업이 바뀌면 버린다.
        self._listing: tuple[int, int, datetime, list[CopyRef]] | None = None
        self.open_mailbox = open_mailbox
        self.pause = pause
        self.sleep = sleep
        self.now = now
        self._session: _Session | None = None

    def close(self) -> None:
        self._listing = None
        if self._session is not None:
            self._session.close()
            self._session = None

    def _mailbox(self) -> Mailbox:
        if self._session is None:
            mailbox, close = self.open_mailbox()
            self._session = _Session(mailbox, close)
        return self._session.mailbox

    def run_batch(self, ctx: BatchContext, cursor: Any | None) -> BatchResult:
        source_id = int(ctx.params["source_id"])
        full = ctx.params.get("mode", "incremental") == "full"
        limit = int(ctx.params.get("fetch_limit", NIGHTLY_FETCH_LIMIT if full else HOURLY_FETCH_LIMIT))
        if cursor is None:
            src = ctx.conn.execute(
                "SELECT store_record_key FROM source WHERE id = ?", (source_id,)
            ).fetchone()
            folders = [
                [int(r["id"]), r["folder_key"], src["store_record_key"], r["path"]]
                for r in ctx.conn.execute(
                    "SELECT id, folder_key, path FROM folder WHERE source_id = ? AND watched = 1 ORDER BY id",
                    (source_id,),
                )
            ]
            cursor = {"folders": folders, "fi": 0, "fetched": 0, "completed": {}}
        folders, fi, fetched = cursor["folders"], int(cursor["fi"]), int(cursor["fetched"])
        if fi >= len(folders):
            self.close()
            return BatchResult(cursor=cursor, processed=0, done=True)

        folder_id, entry_id, store_id, path = folders[fi]
        com_folder = ComFolder(entry_id, store_id, path)
        mailbox = self._mailbox()
        cap = Capturer(ctx.conn, self.blobs)
        scan = Scan(id=ctx.job_id, source_id=source_id, full=full)
        mi = int(cursor.get("mi", 0))
        # 이 폴더 안에서의 상태: 지금까지 모두 처리했는지, 가장 오래된 받은 시각
        complete = bool(cursor.get("complete", True))
        oldest_received = cursor.get("oldest")
        listing = self._listing
        if listing is None or listing[0] != ctx.job_id or listing[1] != folder_id:
            since = None
            if not full:
                row = ctx.conn.execute(
                    "SELECT last_sync_utc FROM folder WHERE id = ?", (folder_id,)
                ).fetchone()
                if row["last_sync_utc"]:
                    since = datetime.fromisoformat(row["last_sync_utc"].replace("Z", "+00:00")) - SYNC_OVERLAP
            listed_at = self.now()
            listing = (ctx.job_id, folder_id, listed_at, list(mailbox.list_items(com_folder, since)))
            self._listing = listing
            if mi > 0:
                # 다시 시작해 목록을 새로 받았다. 순서가 바뀌었을 수 있어 이번 실행에서는 완료로 치지 않는다.
                complete = False
        listed_at, refs = listing[2], listing[3]

        processed = 0
        cutoff = self.cutoff()
        for ref in refs[mi : mi + self.chunk]:
            processed += 1
            if ref.received_at is not None and (oldest_received is None or ref.received_at < oldest_received):
                oldest_received = ref.received_at
            if (
                cutoff is not None
                and not in_range(ref.received_at, cutoff)
                and not cap.known_copy(source_id, ref.copy_key)
            ):
                continue  # 시작일 밖의 처음 보는 항목은 가져오지 않는다
            if fetched >= limit and self._needs_fetch(ctx.conn, source_id, ref):
                complete = False  # 남은 항목은 다음 실행으로
                continue

            def fetch(ref: CopyRef = ref) -> Captured:
                nonlocal fetched
                fetched += 1
                captured = mailbox.fetch(ref, com_folder)
                self.sleep(self.pause)
                return captured

            outcome = ctx.isolate(
                "capture",
                f"outlook:{source_id}:{ref.copy_key}",
                partial(cap.capture, scan, folder_id, ref, fetch),
            )
            if outcome is None:
                complete = False  # 실패한 항목이 있으면 다음 실행에서 다시 본다
            elif outcome[0] == Outcome.SKIPPED:
                continue
        mi += processed

        state = {"folders": folders, "fetched": fetched, "completed": cursor.get("completed", {})}
        if mi < len(refs):
            return BatchResult(
                cursor={**state, "fi": fi, "mi": mi, "complete": complete, "oldest": oldest_received},
                processed=processed,
                done=False,
            )

        self._listing = None
        if complete:
            if full:
                state["completed"][str(folder_id)] = oldest_received
            ctx.conn.execute(
                "UPDATE folder SET last_sync_utc = ? WHERE id = ?",
                (listed_at.replace(microsecond=0).isoformat().replace("+00:00", "Z"), folder_id),
            )
        done = fi + 1 >= len(folders)
        if done:
            if full:
                # 다른 폴더의 새 EntryID·같은 SearchKey를 먼저 처리한 뒤 사라짐을 확정한다.
                boundaries = {int(k): v for k, v in state["completed"].items()}
                cap.finish_scan(scan, list(boundaries), boundaries)
            ctx.conn.execute(
                "UPDATE source SET last_scan_at = ?, status = 'active' WHERE id = ?",
                (listed_at.replace(microsecond=0).isoformat().replace("+00:00", "Z"), source_id),
            )
            self.close()
        return BatchResult(cursor={**state, "fi": fi + 1, "mi": 0}, processed=processed, done=done)

    @staticmethod
    def _needs_fetch(conn: sqlite3.Connection, source_id: int, ref: CopyRef) -> bool:
        """한도를 넘은 뒤에도 원본을 가져오지 않는 항목(이미 아는 사본, 다른 원천의 사본)은 계속 처리한다."""
        row = conn.execute(
            "SELECT last_modified_utc FROM mail_copy WHERE source_id = ? AND copy_key = ?",
            (source_id, ref.copy_key),
        ).fetchone()
        if row is not None:
            return ref.last_modified is not None and ref.last_modified != row["last_modified_utc"]
        if ref.search_key:
            return (
                conn.execute(
                    "SELECT 1 FROM mail WHERE search_key = ? AND is_restored = 0 LIMIT 1", (ref.search_key,)
                ).fetchone()
                is None
            )
        return True


@dataclass(frozen=True)
class SyncResult:
    path: str  # com | pst_fallback | skipped | failed
    state: JobState | None
    detail: str = ""


def sync_outlook(
    store: Store,
    runner: JobRunner,
    *,
    source_id: int,
    mode: str,
    allow_launch: bool,
    connect: Callable[[bool], Any],
    fallback_pst_sources: Sequence[int] = (),
    sleep: Callable[[float], None] = time.sleep,
    execute: Callable[[str, dict[str, Any]], JobState] | None = None,
    fetch_limit: int | None = None,
    stop_requested: Callable[[], bool] | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> SyncResult:
    """Outlook 동기화 한 번. ADR-0004의 자동 실행 규칙과 PST 대체 경로를 따른다.

    - 1시간 작업(`allow_launch=False`): Outlook이 꺼져 있으면 띄우지 않고 건너뛴다.
    - 02:00 작업·"지금 동기화"(`allow_launch=True`): 창 없이 띄우고, 실패하면 15분 간격으로 최대 4회 다시
      시도한다.
      모두 실패하면 Outlook 메일함을 복사해 두는 PST(`fallback_pst_sources`)를 읽는다.
    `connect(launch)`는 열린 세션(닫기 가능한 객체)을 돌려주거나 `OutlookUnavailableError`를 올린다.
    """

    def run(kind: str, params: dict[str, Any]) -> JobState:
        return (
            execute(kind, params)
            if execute
            else runner.run(runner.submit(kind, params), stop_requested=stop_requested)
        )

    def check_stop() -> None:
        if stop_requested and stop_requested():
            raise GpuInterrupted()

    def wait(seconds: float) -> None:
        # 주입한 sleep이 실제 시계를 움직이지 않는 기존 시험도 같은 대기량을 소비한다.
        remaining = seconds
        while remaining > 0:
            check_stop()
            interval = min(0.25, remaining)
            started = clock()
            sleep(interval)
            remaining -= max(interval, clock() - started)
        check_stop()

    def launch() -> Any:
        check_stop()
        return connect(True)

    def fallback(detail: str) -> SyncResult:
        if stop_requested and stop_requested():
            return SyncResult("pst_fallback", JobState.PAUSED)
        if not fallback_pst_sources:
            return SyncResult("failed", JobState.FAILED, detail)
        for source in fallback_pst_sources:
            if stop_requested and stop_requested():
                return SyncResult("pst_fallback", JobState.PAUSED)
            state = run(PST_CAPTURE, {"source_id": source})
            if state != JobState.DONE:
                return SyncResult("pst_fallback", state, detail)
        return SyncResult("pst_fallback", JobState.DONE, detail)

    try:
        check_stop()
        session = (
            launch_with_retries(launch, sleep=wait if stop_requested else sleep)
            if allow_launch
            else connect(False)
        )
    except GpuInterrupted:
        return SyncResult("com", JobState.PAUSED)
    except OutlookUnavailableError as exc:
        if not allow_launch:
            return SyncResult("skipped", None, str(exc))
        return fallback(str(exc))
    handler = runner.handlers.get(COM_CAPTURE)
    if not isinstance(handler, ComCaptureJob):
        session.close()
        raise TypeError("COM 수집 처리기가 등록되지 않았다")
    closed = False

    def close_session() -> None:
        nonlocal closed
        if not closed:
            closed = True
            session.close()

    handler.open_mailbox = lambda: (session.mailbox(), close_session)
    try:
        arguments: dict[str, Any] = {"source_id": source_id, "mode": mode}
        if fetch_limit is not None:
            arguments["fetch_limit"] = fetch_limit
        state = run(COM_CAPTURE, arguments)
    finally:
        handler.close()
        close_session()
    if state == JobState.FAILED and allow_launch:
        return fallback("COM 수집 실패")
    return SyncResult("com", state)
