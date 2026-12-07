"""첫 배치 가져오기: 처음 가져오기에서 모든 원천의 날짜만 훑어 최신 N통만 본문까지 가져온다.

원본을 모두 읽은 뒤 물결을 돌면 시작일 안 메일 전부의 본문·첨부를 읽어야 첫 검색이 열린다
(수집 설계 "첫 배치 가져오기", 2026-11-30 사용자 결정). 나머지 원본은 빌드가 물결 뒤에 붙이는
PST 가져오기·Outlook 전체 읽기가 읽고, 여기서 가져온 사본은 그때 기존 사본으로 본다.

- 훑기(`list`): PST는 값싼 속성 묶음, Outlook은 목록 표만 읽는다. 체크포인트에는 최신 N개 후보만 둔다.
- 가져오기(`capture`): 고른 후보를 최신순으로 한 통씩 기존 수집 경로로 넣는다.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable
from dataclasses import asdict
from functools import partial
from pathlib import Path
from time import monotonic
from typing import Any

from mailmgr.core.config.start_date import in_range
from mailmgr.core.jobs import BatchContext, BatchResult
from mailmgr.core.store import BlobStore
from mailmgr.features.ingestion.adapters.outlook_com import ComFolder
from mailmgr.features.ingestion.adapters.pst import PstLockedError, PstReader, item_props, read_message
from mailmgr.features.ingestion.capture import Captured, Capturer, CopyRef, Scan, copy_ref_from_bag
from mailmgr.features.ingestion.com_job import Mailbox
from mailmgr.features.ingestion.domain.props import PR_CLIENT_SUBMIT_TIME, MessageBag, iso_utc

FIRST_BATCH = "ingestion.first_batch"
logger = logging.getLogger(__name__)
LIST_SECONDS = 1.0  # PST 훑기 묶음 하나의 시간. 멈춤 요청을 묶음 사이에서 확인한다.

Candidate = dict[str, Any]


def _order(candidate: Candidate) -> tuple[bool, str]:
    return candidate["at"] is not None, candidate["at"] or ""


class FirstBatchJob:
    kind = FIRST_BATCH

    def __init__(
        self,
        blobs: BlobStore,
        open_mailbox: Callable[[], tuple[Mailbox, Callable[[], None]]],
        *,
        cutoff: Callable[[], str | None] = lambda: None,
        open_pst: Callable[[Path], PstReader] = PstReader,
        clock: Callable[[], float] = monotonic,
        list_seconds: float = LIST_SECONDS,
    ) -> None:
        self.blobs = blobs
        self.open_mailbox = open_mailbox
        self.cutoff = cutoff
        self.open_pst = open_pst
        self.clock = clock
        self.list_seconds = list_seconds
        self._job: int | None = None
        self._readers: dict[int, PstReader] = {}
        self._session: tuple[Mailbox, Callable[[], None]] | None = None

    def close(self) -> None:
        for reader in self._readers.values():
            reader.close()
        self._readers = {}
        if self._session is not None:
            self._session[1]()
            self._session = None

    def finish(self) -> None:
        self.close()

    def _pst(self, source_id: int, path: str) -> PstReader:
        if source_id not in self._readers:
            self._readers[source_id] = self.open_pst(Path(path))
        return self._readers[source_id]

    def _mailbox(self) -> Mailbox:
        if self._session is None:
            self._session = self.open_mailbox()
        return self._session[0]

    def run_batch(self, ctx: BatchContext, cursor: Any | None) -> BatchResult:
        if self._job != ctx.job_id:
            self.close()
            self._job = ctx.job_id
        size = int(ctx.params.get("size", 200))
        cap = Capturer(ctx.conn, self.blobs)
        if cursor is None:
            cursor = {"phase": "list", "sources": _sources(ctx.conn), "si": 0, "fi": 0, "mi": 0, "top": []}
        if cursor["phase"] == "list":
            return self._list(ctx, cap, cursor, size)
        return self._capture(ctx, cap, cursor)

    # --- 훑기 -------------------------------------------------------------------------------------
    def _list(self, ctx: BatchContext, cap: Capturer, cursor: dict[str, Any], size: int) -> BatchResult:
        cutoff = self.cutoff()
        top: list[Candidate] = cursor["top"]
        sources = cursor["sources"]
        processed = 0
        started = self.clock()
        while cursor["si"] < len(sources) and size > 0:
            source_id, kind, location = sources[cursor["si"]]
            if kind == "pst":
                scanned, finished = self._list_pst(
                    ctx, cap, cursor, source_id, location, cutoff, size, started
                )
            else:
                scanned, finished = self._list_outlook(ctx, cap, cursor, source_id, location, cutoff, size)
            processed += scanned
            if finished:
                cursor.update(si=cursor["si"] + 1, fi=0, mi=0, folders=None)
            if not finished or kind != "pst" or self.clock() - started >= self.list_seconds:
                break
        listing = cursor["si"] < len(sources) and size > 0
        if listing:
            return BatchResult(cursor, processed, False, remaining=_pst_left(cursor) + size)
        picked = sorted(top, key=_order, reverse=True)[:size]
        nxt = {"phase": "capture", "picked": picked, "pi": 0}
        return BatchResult(nxt, processed, not picked, remaining=len(picked))

    def _list_pst(
        self,
        ctx: BatchContext,
        cap: Capturer,
        cursor: dict[str, Any],
        source_id: int,
        path: str,
        cutoff: str | None,
        size: int,
        started: float,
    ) -> tuple[int, bool]:
        try:
            reader = self._pst(source_id, path)
        except PstLockedError:
            # Outlook이 연 PST: 나머지 가져오기·야간 작업이 다시 읽는다.
            ctx.conn.execute("UPDATE source SET status='pending_locked' WHERE id=?", (source_id,))
            return 0, True
        except OSError:
            # 열 수 없는 PST 하나로 첫 배치 전체를 멈추지 않는다. 나머지 가져오기 단계가 실패로 보인다.
            logger.warning("", extra={"safe_event": "first_batch_pst_open_failed", "source_id": source_id})
            return 0, True
        if cursor.get("folders") is None:
            cursor["folders"] = [
                [f.nid, cap.folder_id(source_id, str(f.nid), f.path), f.count] for f in reader.folders()
            ]
        folders = cursor["folders"]
        scanned = 0
        while cursor["fi"] < len(folders):
            nid, folder_id, count = folders[cursor["fi"]]
            if cursor["mi"] >= count:
                cursor.update(fi=cursor["fi"] + 1, mi=0)
                continue
            if self.clock() - started >= self.list_seconds:
                return scanned, False
            index = cursor["mi"]
            cursor["mi"] = index + 1
            scanned += 1
            try:
                _, msg = next(reader.messages(nid, index))
                cheap = MessageBag(props=item_props(msg))
            except Exception:
                # 읽지 못한 메일은 후보에서 빼고, 나머지 가져오기가 실패 목록에 남긴다.
                logger.debug("", extra={"safe_event": "first_batch_list_skip"}, exc_info=True)
                continue
            ref = copy_ref_from_bag(cheap, str(msg.identifier), nid=msg.identifier)
            stamp = ref.received_at or iso_utc(cheap.time(PR_CLIENT_SUBMIT_TIME))
            self._offer(
                cap,
                cursor["top"],
                {"s": source_id, "k": "pst", "f": folder_id, "nid": nid, "i": index, "path": path},
                ref,
                stamp,
                cutoff,
                size,
            )
        return scanned, True

    def _list_outlook(
        self,
        ctx: BatchContext,
        cap: Capturer,
        cursor: dict[str, Any],
        source_id: int,
        store_key: str,
        cutoff: str | None,
        size: int,
    ) -> tuple[int, bool]:
        folders = [
            (int(r["id"]), r["folder_key"], r["path"])
            for r in ctx.conn.execute(
                "SELECT id,folder_key,path FROM folder WHERE source_id=? AND watched=1 ORDER BY id",
                (source_id,),
            )
        ]
        if cursor["fi"] >= len(folders):
            return 0, True
        folder_id, entry_id, path = folders[cursor["fi"]]
        scanned = 0
        for ref in self._mailbox().list_items(ComFolder(entry_id, store_key, path), None):
            scanned += 1
            self._offer(
                cap,
                cursor["top"],
                {"s": source_id, "k": "outlook", "f": folder_id, "folder": [entry_id, store_key, path]},
                ref,
                ref.received_at,
                cutoff,
                size,
            )
        cursor["fi"] += 1
        return scanned, cursor["fi"] >= len(folders)

    @staticmethod
    def _offer(
        cap: Capturer,
        top: list[Candidate],
        place: Candidate,
        ref: CopyRef,
        stamp: str | None,
        cutoff: str | None,
        size: int,
    ) -> None:
        if not in_range(stamp, cutoff):
            return
        candidate = {**place, "at": stamp, "ref": asdict(ref)}
        if len(top) >= size and _order(candidate) <= _order(top[-1]):
            return
        if cap.known_copy(int(place["s"]), ref.copy_key):
            return
        if ref.search_key and any(c["ref"]["search_key"] == ref.search_key for c in top):
            return
        top.append(candidate)
        top.sort(key=_order, reverse=True)
        del top[size:]

    # --- 가져오기 ---------------------------------------------------------------------------------
    def _capture(self, ctx: BatchContext, cap: Capturer, cursor: dict[str, Any]) -> BatchResult:
        picked: list[Candidate] = cursor["picked"]
        index = int(cursor["pi"])
        if index < len(picked):
            candidate = picked[index]
            # 후보를 고른 뒤 설정이 바뀌거나 작업을 재개할 수 있다.
            if in_range(candidate["at"], self.cutoff()):
                ctx.isolate(
                    "capture",
                    f"first:{candidate['s']}:{candidate['ref']['copy_key']}",
                    partial(self._one, ctx, cap, candidate),
                )
            index += 1
        cursor = {**cursor, "pi": index}
        return BatchResult(cursor, 1, index >= len(picked), remaining=len(picked) - index)

    def _one(self, ctx: BatchContext, cap: Capturer, candidate: Candidate) -> None:
        source_id = int(candidate["s"])
        scan = Scan(id=ctx.job_id, source_id=source_id, full=False)
        ref = CopyRef(**candidate["ref"])
        if candidate["k"] == "pst":
            reader = self._pst(source_id, candidate["path"])
            _, msg = next(reader.messages(int(candidate["nid"]), int(candidate["i"])))

            def fetch_pst() -> Captured:
                m = read_message(msg)
                return Captured(format="pst_props", bag=m.bag, attachment_data=m.attachment_data)

            cap.capture(scan, int(candidate["f"]), ref, fetch_pst)
            return
        folder = ComFolder(*candidate["folder"])
        mailbox = self._mailbox()
        cap.capture(scan, int(candidate["f"]), ref, lambda: mailbox.fetch(ref, folder))


def _sources(conn: sqlite3.Connection) -> list[list[Any]]:
    """읽을 원천: PST(대기 중이던 것도 다시 시도)와 감시 폴더가 있는 Outlook, 번호 순서."""
    out: list[list[Any]] = []
    for row in conn.execute(
        "SELECT id,kind,path,store_record_key FROM source WHERE status IN ('active','pending_locked')"
        " AND kind IN ('pst','outlook') ORDER BY id"
    ):
        if row["kind"] == "pst":
            out.append([int(row["id"]), "pst", row["path"]])
        elif (
            row["kind"] == "outlook"
            and conn.execute(
                "SELECT 1 FROM folder WHERE source_id=? AND watched=1 LIMIT 1", (row["id"],)
            ).fetchone()
        ):
            out.append([int(row["id"]), "outlook", row["store_record_key"]])
    return out


def _pst_left(cursor: dict[str, Any]) -> int:
    folders = cursor.get("folders") or []
    fi, mi = int(cursor["fi"]), int(cursor["mi"])
    return sum(int(f[2]) for f in folders[fi:]) - (mi if fi < len(folders) else 0)
