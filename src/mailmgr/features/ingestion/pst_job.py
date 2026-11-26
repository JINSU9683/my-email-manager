"""PST 적재 작업: PST 하나를 폴더 깊이 우선·메시지 순번으로 훑어 원본층에 넣는다.

진행 위치는 (폴더 순번, 메시지 순번)이다. 묶음마다 작업 실행기가 데이터·진행 위치·이벤트를 한 트랜잭션에
저장하므로 중간에 멈춰도 이어서 한다. 한 통이 실패하면 그 통만 실패 목록에 남긴다.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any

from mailmgr.core.config.start_date import in_range
from mailmgr.core.jobs import BatchContext, BatchResult
from mailmgr.core.store import BlobStore, now_utc
from mailmgr.features.ingestion.adapters.pst import PstLockedError, PstReader, item_props, read_message
from mailmgr.features.ingestion.capture import Captured, Capturer, Scan, _rowid, copy_ref_from_bag
from mailmgr.features.ingestion.domain.props import PR_CLIENT_SUBMIT_TIME, MessageBag, iso_utc

PST_CAPTURE = "ingestion.pst_capture"
BATCH_SIZE = 50


def register_pst(conn: sqlite3.Connection, path: Path) -> int:
    """PST를 원천으로 등록한다. 경로가 바뀌어도 스토어 RecordKey가 같으면 같은 원천이다."""
    path = Path(path).resolve()
    try:
        with PstReader(path) as reader:
            record_key = reader.store_record_key().hex()
    except PstLockedError:
        row = conn.execute("SELECT id FROM source WHERE kind = 'pst' AND path = ?", (str(path),)).fetchone()
        if row is not None:
            conn.execute("UPDATE source SET status = 'pending_locked' WHERE id = ?", (row["id"],))
            return int(row["id"])
        cur = conn.execute(
            "INSERT INTO source (kind, path, display_name, status) VALUES ('pst', ?, ?, 'pending_locked')",
            (str(path), path.name),
        )
        return _rowid(cur)
    row = conn.execute(
        "SELECT id FROM source WHERE kind = 'pst' AND (store_record_key = ? OR (store_record_key IS NULL AND "
        "path = ?))",
        (record_key, str(path)),
    ).fetchone()
    if row is not None:
        conn.execute(
            "UPDATE source SET path = ?, store_record_key = ?, status = 'active' WHERE id = ?",
            (str(path), record_key, row["id"]),
        )
        return int(row["id"])
    cur = conn.execute(
        "INSERT INTO source (kind, path, store_record_key, display_name) VALUES ('pst', ?, ?, ?)",
        (str(path), record_key, path.name),
    )
    return _rowid(cur)


class PstCaptureJob:
    kind = PST_CAPTURE

    def __init__(
        self,
        blobs: BlobStore,
        batch_size: int = BATCH_SIZE,
        *,
        cutoff: Callable[[], str | None] = lambda: None,
    ) -> None:
        self.blobs = blobs
        self.batch_size = batch_size
        # 가져오기 시작일 경계(UTC). 묶음마다 다시 읽는다(수집 설계 "가져오기 시작일").
        self.cutoff = cutoff
        self._reader: tuple[int, PstReader] | None = None

    def close(self) -> None:
        if self._reader is not None:
            self._reader[1].close()
            self._reader = None

    def finish(self) -> None:
        self.close()

    def on_failure(self, ctx: BatchContext, exc: Exception) -> None:
        # 묶음 롤백 뒤 별도 실패 기록 트랜잭션에서 원천의 대기 상태를 남긴다.
        if isinstance(exc, PstLockedError):
            ctx.conn.execute(
                "UPDATE source SET status='pending_locked' WHERE id=?", (int(ctx.params["source_id"]),)
            )

    def _open(self, job_id: int, path: str) -> PstReader:
        if self._reader is None or self._reader[0] != job_id:
            self.close()
            self._reader = (job_id, PstReader(Path(path)))
        return self._reader[1]

    def run_batch(self, ctx: BatchContext, cursor: Any | None) -> BatchResult:
        source_id = int(ctx.params["source_id"])
        src = ctx.conn.execute("SELECT * FROM source WHERE id = ?", (source_id,)).fetchone()
        if src is None:
            raise KeyError(f"없는 원천: {source_id}")
        try:
            reader = self._open(ctx.job_id, src["path"])
        except PstLockedError:
            ctx.conn.execute("UPDATE source SET status = 'pending_locked' WHERE id = ?", (source_id,))
            raise
        cap = Capturer(ctx.conn, self.blobs)
        scan = Scan(id=ctx.job_id, source_id=source_id, full=True)

        cutoff = self.cutoff()
        if ctx.params.get("retry_failed"):
            return self._retry(ctx, cursor, reader, cap, source_id, cutoff)

        if cursor is None:
            folders = [
                [f.nid, cap.folder_id(source_id, str(f.nid), f.path), f.count] for f in reader.folders()
            ]
            cursor = {"folders": folders, "fi": 0, "mi": 0}
            total = sum(f[2] for f in folders)
        else:
            reader.folders()
            total = None

        folders = cursor["folders"]
        fi, mi = int(cursor["fi"]), int(cursor["mi"])
        processed = 0
        while fi < len(folders) and processed < self.batch_size:
            nid, folder_id, count = folders[fi]
            if mi >= count:
                fi, mi = fi + 1, 0
                continue
            index = mi
            ctx.isolate(
                "capture",
                f"pst:{source_id}:{nid}:{index}",
                partial(self._one, cap, scan, reader, nid, folder_id, index, cutoff),
            )
            processed += 1
            mi += 1

        done = fi >= len(folders)
        if done:
            cap.finish_scan(scan, [f[1] for f in folders])
            st = Path(src["path"]).stat()
            ctx.conn.execute(
                "UPDATE source SET status = 'active', last_scan_at = ?, file_size = ?, file_mtime = ? WHERE "
                "id = ?",
                (
                    now_utc(),
                    st.st_size,
                    datetime.fromtimestamp(st.st_mtime, UTC).replace(microsecond=0).isoformat(),
                    source_id,
                ),
            )
            self.close()
        return BatchResult(
            cursor={"folders": folders, "fi": fi, "mi": mi}, processed=processed, done=done, total=total
        )

    def _retry(
        self,
        ctx: BatchContext,
        cursor: Any | None,
        reader: PstReader,
        cap: Capturer,
        source_id: int,
        cutoff: str | None = None,
    ) -> BatchResult:
        reader.folders()
        if cursor is None:
            refs = [
                r[0]
                for r in ctx.conn.execute(
                    "SELECT DISTINCT f.item_ref FROM job_failure f JOIN job j ON j.id=f.job_id"
                    " WHERE j.kind=? AND f.resolved=0 AND f.item_ref LIKE ?"
                    " AND (? IS NULL OR f.job_id=?) ORDER BY f.item_ref",
                    (
                        PST_CAPTURE,
                        f"pst:{source_id}:%",
                        ctx.params.get("retry_job_id"),
                        ctx.params.get("retry_job_id"),
                    ),
                )
            ]
            cursor = {"refs": refs, "offset": 0}
        refs, start = cursor["refs"], int(cursor["offset"])
        selected = refs[start : start + self.batch_size]
        scan = Scan(id=ctx.job_id, source_id=source_id, full=False)
        for ref in selected:
            _, _, nid_text, index_text = ref.split(":")
            nid, index = int(nid_text), int(index_text)
            folder = ctx.conn.execute(
                "SELECT id FROM folder WHERE source_id=? AND folder_key=?", (source_id, str(nid))
            ).fetchone()
            ctx.isolate("capture", ref, partial(self._one, cap, scan, reader, nid, folder[0], index, cutoff))
        offset = start + len(selected)
        return BatchResult({"refs": refs, "offset": offset}, len(selected), offset >= len(refs), len(refs))

    @staticmethod
    def _one(
        cap: Capturer,
        scan: Scan,
        reader: PstReader,
        nid: int,
        folder_id: int,
        index: int,
        cutoff: str | None = None,
    ) -> None:
        _, msg = next(reader.messages(nid, index))
        cheap = MessageBag(props=item_props(msg))
        ref = copy_ref_from_bag(cheap, str(msg.identifier), nid=msg.identifier)
        if cutoff is not None:
            stamp = ref.received_at or iso_utc(cheap.time(PR_CLIENT_SUBMIT_TIME))
            if not in_range(stamp, cutoff) and not cap.known_copy(scan.source_id, ref.copy_key):
                return  # 시작일 밖의 처음 보는 메일은 본문·첨부를 읽지 않는다

        def fetch() -> Captured:
            m = read_message(msg)
            return Captured(format="pst_props", bag=m.bag, attachment_data=m.attachment_data)

        cap.capture(scan, folder_id, ref, fetch)
