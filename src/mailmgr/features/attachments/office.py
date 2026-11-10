"""Office 대기 첨부를 한 문서씩 처리하고 기존 텍스트 사건으로 잇는다."""

from __future__ import annotations

import sqlite3
import tempfile
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any

from mailmgr.core.events import ATTACHMENT_TEXT_READY, mark_done, unfinished
from mailmgr.core.jobs import BatchContext, BatchResult
from mailmgr.core.store import BlobStore, now_utc
from mailmgr.features.attachments.adapters.sniff import extension
from mailmgr.features.attachments.ports import OfficeReader
from mailmgr.features.attachments.service import MailState, _announce, _eligible_mails

OFFICE = "attachments.office"
OFFICE_SETTING = "attachments.office_enabled"
MAX_BYTES = 50 * 1024**2
PENDING_SCOPE = " FROM attachment_text WHERE status='needs_office' AND blob_hash>?"


def office_pending() -> tuple[str, tuple[Any, ...]]:
    receipt, args = unfinished(OFFICE, {ATTACHMENT_TEXT_READY})
    return (
        "EXISTS (SELECT 1 FROM attachment a JOIN attachment_text t ON t.blob_hash=a.blob_hash"  # noqa: S608
        " WHERE a.mail_id=m.id AND t.status='needs_office') AND (" + receipt + ")",
        args,
    )


def _scope(mail_ids: list[int]) -> tuple[str, tuple[Any, ...]]:
    marks = ",".join("?" for _ in mail_ids)
    return (
        " AND blob_hash IN (SELECT blob_hash FROM attachment WHERE mail_id IN (" + marks + ")"  # noqa: S608
        " UNION SELECT blob_hash FROM body_image WHERE mail_id IN (" + marks + "))",
        (*mail_ids, *mail_ids),
    )


def office_format(detected: str, filename: str | None) -> tuple[str, str] | None:
    kind = (
        detected if detected in {"doc", "docx", "xlsx", "xlsm", "xls", "ppt", "pptx"} else extension(filename)
    )
    if kind in {"doc", "docx", "docm"}:
        return "word", kind
    if kind in {"xls", "xlsx", "xlsm"}:
        return "excel", kind
    if kind in {"ppt", "pptx", "pptm"}:
        return "powerpoint", kind
    return None


def clean_office_temp(data_dir: Path) -> None:
    """서버가 빌드 작업을 시작하기 전에 전용 폴더의 잔여 원본만 지운다."""
    folder = data_dir / "office-temp"
    if folder.is_dir() and not folder.is_symlink():
        for path in folder.glob("office-*"):
            if path.is_file() and not path.is_symlink():
                path.unlink(missing_ok=True)


class OfficeJob:
    kind = OFFICE

    def __init__(
        self,
        blobs: BlobStore,
        state: MailState,
        reader: OfficeReader,
        data_dir: Path,
        enabled: Callable[[sqlite3.Connection], bool],
        *,
        timeout: float = 120,
        max_bytes: int = MAX_BYTES,
    ) -> None:
        self.blobs, self.state, self.reader = blobs, state, reader
        self.folder = data_dir / "office-temp"
        self.enabled, self.timeout, self.max_bytes = enabled, timeout, max_bytes

    def _process(self, ctx: BatchContext, digest: str, app: str, suffix: str) -> str | None:
        if self.blobs.path_for(digest).stat().st_size > self.max_bytes:
            ctx.conn.execute(
                "UPDATE attachment_text SET status='failed',text_md='' WHERE blob_hash=?",
                (digest,),
            )
            return "OfficeSizeLimit"
        data = self.blobs.read(digest)
        self.folder.mkdir(parents=True, exist_ok=True)
        path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                prefix="office-", suffix="." + suffix, dir=self.folder, delete=False
            ) as f:
                path = Path(f.name)
                f.write(data)
            got = self.reader.read(path, app, self.timeout)
        except Exception:
            # COM의 오류 문자열에는 경로·문서 내용이 섞일 수 있다.
            ctx.conn.execute(
                "UPDATE attachment_text SET status='failed',text_md='' WHERE blob_hash=?", (digest,)
            )
            return "OfficeReadError"
        finally:
            if path is not None:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    raise RuntimeError("OfficeTempCleanupFailed") from None
        ctx.conn.execute(
            "UPDATE attachment_text SET status=?,text_md=?,extractor=?,created_at=? WHERE blob_hash=?",
            (got.status, got.text if got.status == "done" else "", got.extractor, now_utc(), digest),
        )
        _announce(ctx.conn, self.state, digest)
        return "OfficeReadFailed" if got.status == "failed" else None

    def run_batch(self, ctx: BatchContext, cursor: Any | None) -> BatchResult:
        ids = ctx.params.get("mail_ids")
        scope, scope_args = _scope(ids) if ids is not None else ("", ())
        if not self.enabled(ctx.conn):
            if ids is not None:
                mark_done(ctx.conn, OFFICE, ids, {ATTACHMENT_TEXT_READY})
            return BatchResult(cursor, 0, True, remaining=0)
        available = self.reader.available()
        if not any(available.values()):
            if ids is not None:
                mark_done(ctx.conn, OFFICE, ids, {ATTACHMENT_TEXT_READY})
            return BatchResult(cursor, 0, True, remaining=0)
        retry = bool(ctx.params.get("retry_failed"))
        if retry:
            hashes = ctx.failed_items(OFFICE, str(cursor or ""), 1)
        else:
            hashes = [
                r[0]
                for r in ctx.conn.execute(
                    "SELECT blob_hash" + PENDING_SCOPE + scope + " ORDER BY blob_hash LIMIT 1",
                    (str(cursor or ""), *scope_args),
                )
            ]
        if not hashes:
            if ids is not None:
                mark_done(ctx.conn, OFFICE, ids, {ATTACHMENT_TEXT_READY})
            return BatchResult(cursor, 0, True, remaining=0)
        digest = hashes[0]
        row = ctx.conn.execute(
            "SELECT detected_type FROM attachment_text WHERE blob_hash=?", (digest,)
        ).fetchone()
        if row is not None and _eligible_mails(ctx.conn, self.state, digest):
            # 같은 해시의 다른 이름도 살핀다. Office 종류를 모르는 암호화 파일은 대기를 유지한다.
            candidates = [
                office_format(row[0], r[0])
                for r in ctx.conn.execute(
                    "SELECT filename FROM attachment WHERE blob_hash=? ORDER BY id",
                    (digest,),
                )
            ]
            target = next((t for t in candidates if t and available.get(t[0])), None)
            if target:
                failure = ctx.isolate(OFFICE, digest, partial(self._process, ctx, digest, *target))
                if failure:
                    ctx.record_failure(OFFICE, digest, failure)
        remaining = (
            ctx.failed_count(OFFICE, digest)
            if retry
            else int(
                ctx.conn.execute("SELECT COUNT(*)" + PENDING_SCOPE + scope, (digest, *scope_args)).fetchone()[
                    0
                ]
            )
        )
        return BatchResult(digest, 1, False, remaining=remaining)
