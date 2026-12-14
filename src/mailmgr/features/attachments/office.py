"""Office 대기 첨부를 한 문서씩 처리하고 기존 텍스트 사건으로 잇는다."""

from __future__ import annotations

import json
import logging
import sqlite3
import tempfile
from collections.abc import Callable, Collection
from functools import partial
from pathlib import Path
from time import sleep
from typing import Any

from mailmgr.core.events import ATTACHMENT_TEXT_READY, mark_done, unfinished
from mailmgr.core.file_skip import EMPTY_SKIP, SkipRule
from mailmgr.core.jobs import BatchContext, BatchResult
from mailmgr.core.store import BlobStore, now_utc
from mailmgr.features.attachments.adapters.sniff import extension
from mailmgr.features.attachments.domain.result import Extracted
from mailmgr.features.attachments.ports import OfficeReader
from mailmgr.features.attachments.service import MailState, _announce, _eligible_mails

OFFICE = "attachments.office"
OFFICE_SETTING = "attachments.office_enabled"
MAX_BYTES = 50 * 1024**2
PENDING_SCOPE = " FROM attachment_text WHERE status='needs_office' AND blob_hash>?"


def office_pending(
    skip: SkipRule | None = None,
    *,
    conn: sqlite3.Connection | None = None,
    skipped: Collection[str] | None = None,
) -> tuple[str, tuple[Any, ...]]:
    receipt, args = unfinished(OFFICE, {ATTACHMENT_TEXT_READY})
    skip_set: frozenset[str] = frozenset()
    if skipped is not None:
        skip_set = frozenset(skipped)
    elif skip is not None and skip.extensions and conn is not None:
        skip_set = skip.skipped_hashes(conn)
    union_refs = (
        "(SELECT a.blob_hash, a.filename FROM attachment a WHERE a.mail_id=m.id AND a.blob_hash IS NOT NULL"
        " UNION SELECT am.member_hash AS blob_hash, am.path AS filename"
        " FROM attachment a JOIN archive_member am ON am.archive_hash=a.blob_hash"
        " WHERE a.mail_id=m.id AND a.is_inline=0 AND am.status='ok' AND am.member_hash IS NOT NULL)"
    )
    if skip_set:
        return (
            "EXISTS (SELECT 1 FROM " + union_refs + " refs"  # noqa: S608
            " JOIN attachment_text t ON t.blob_hash=refs.blob_hash"
            " WHERE t.status='needs_office'"
            " AND refs.blob_hash NOT IN (SELECT value FROM json_each(?))) AND (" + receipt + ")",
            (json.dumps(sorted(skip_set)), *args),
        )
    if skip is not None and skip.extensions and conn is None and skipped is None:
        exts = sorted(skip.extensions)
        name_checks = " OR ".join("lower(refs.filename) LIKE ?" for _ in exts)
        like_args = tuple(f"%.{ext}" for ext in exts)
        return (
            "EXISTS (SELECT 1 FROM " + union_refs + " refs"  # noqa: S608
            " JOIN attachment_text t ON t.blob_hash=refs.blob_hash"
            " WHERE t.status='needs_office'"
            f" AND NOT (refs.filename IS NOT NULL AND ({name_checks}))) AND (" + receipt + ")",
            (*like_args, *args),
        )
    return (
        "EXISTS (SELECT 1 FROM " + union_refs + " refs"  # noqa: S608
        " JOIN attachment_text t ON t.blob_hash=refs.blob_hash"
        " WHERE t.status='needs_office') AND (" + receipt + ")",
        args,
    )


def _scope(mail_ids: list[int]) -> tuple[str, tuple[Any, ...]]:
    marks = ",".join("?" for _ in mail_ids)
    return (
        " AND blob_hash IN (SELECT blob_hash FROM attachment WHERE mail_id IN (" + marks + ")"  # noqa: S608
        " UNION SELECT blob_hash FROM body_image WHERE mail_id IN (" + marks + ")"
        " UNION SELECT am.member_hash FROM attachment a JOIN archive_member am ON am.archive_hash=a.blob_hash"
        " WHERE a.mail_id IN (" + marks + ") AND a.is_inline=0 AND am.status='ok'"
        " AND am.member_hash IS NOT NULL)",
        (*mail_ids, *mail_ids, *mail_ids),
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
        wait: Callable[[float], None] = sleep,
        skip: SkipRule | Callable[[], SkipRule] = EMPTY_SKIP,
    ) -> None:
        self.blobs, self.state, self.reader = blobs, state, reader
        self.folder = data_dir / "office-temp"
        self.enabled, self.timeout, self.max_bytes = enabled, timeout, max_bytes
        self.wait = wait
        self._skip_source = skip
        self._skipped: frozenset[str] | None = None
        self._prepared: tuple[str, tuple[Extracted | None, str | None]] | None = None

    def _skipped_hashes(self, conn: sqlite3.Connection) -> frozenset[str]:
        if self._skipped is None:
            rule = self._skip_source() if callable(self._skip_source) else self._skip_source
            self._skipped = rule.skipped_hashes(conn)
        return self._skipped

    def _skip_scope(self, conn: sqlite3.Connection) -> tuple[str, tuple[Any, ...]]:
        skipped = self._skipped_hashes(conn)
        if not skipped:
            return "", ()
        return " AND blob_hash NOT IN (SELECT value FROM json_each(?))", (json.dumps(sorted(skipped)),)

    def _read(self, path: Path, app: str) -> tuple[Extracted | None, str | None]:
        got = None
        error = None
        for attempt in range(3):
            try:
                got = self.reader.read(path, app, self.timeout)
                category = (
                    "protected"
                    if got.status == "protected"
                    else "timeout"
                    if got.failure_reason == "timeout"
                    else "other"
                )
                error = "OfficeTimeout" if category == "timeout" else "OfficeReadFailed"
                if got.status == "done":
                    return got, None
            except Exception as exc:
                category = "timeout" if isinstance(exc, TimeoutError) else "other"
                error = "OfficeTimeout" if category == "timeout" else "OfficeReadError"
            logging.getLogger(__name__).warning(
                "", extra={"safe_event": "office_attempt", "category": category, "attempt": attempt + 1}
            )
            if category == "protected":
                return got, None
            if attempt < 2:
                self.wait(float(attempt + 1))
        return got, error

    def finish(self) -> None:
        self._prepared = None
        self._skipped = None

    def prepare_batch(self, ctx: BatchContext, cursor: Any | None) -> None:
        self._prepared = None
        if not self.enabled(ctx.conn):
            return
        available = self.reader.available()
        if not any(available.values()):
            return
        ids = ctx.params.get("mail_ids")
        scope, args = _scope(ids) if ids is not None else ("", ())
        skip_sql, skip_args = self._skip_scope(ctx.conn)
        skipped = self._skipped_hashes(ctx.conn)
        hashes = (
            ctx.failed_items(OFFICE, str(cursor or ""), 1)
            if ctx.params.get("retry_failed")
            else [
                row[0]
                for row in ctx.conn.execute(
                    "SELECT blob_hash" + PENDING_SCOPE + scope + skip_sql + " ORDER BY blob_hash LIMIT 1",
                    (str(cursor or ""), *args, *skip_args),
                )
            ]
        )
        if not hashes:
            return
        digest = hashes[0]
        if digest in skipped:
            return
        row = ctx.conn.execute(
            "SELECT detected_type FROM attachment_text WHERE blob_hash=?", (digest,)
        ).fetchone()
        if row is None or not _eligible_mails(ctx.conn, self.state, digest):
            return
        candidates = [
            office_format(row[0], r[0])
            for r in ctx.conn.execute(
                "SELECT filename FROM attachment WHERE blob_hash=? UNION ALL"
                " SELECT path FROM archive_member WHERE member_hash=? AND status='ok'",
                (digest, digest),
            )
        ]
        target = next((value for value in candidates if value and available.get(value[0])), None)
        if target:
            try:
                self._prepared = digest, self._read_document(digest, *target)
            except Exception:
                # 임시 원본 정리 실패도 한 문서의 실패로 격리하며 다음 문서를 막지 않는다.
                self._prepared = digest, (None, "OfficeTempCleanupFailed")

    def _read_document(self, digest: str, app: str, suffix: str) -> tuple[Extracted | None, str | None]:
        path: Path | None = None
        try:
            if self.blobs.path_for(digest).stat().st_size > self.max_bytes:
                return None, "OfficeSizeLimit"
            data = self.blobs.read(digest)
            self.folder.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                prefix="office-", suffix="." + suffix, dir=self.folder, delete=False
            ) as f:
                path = Path(f.name)
                f.write(data)
            return self._read(path, app)
        except Exception:
            return None, "OfficeReadError"
        finally:
            if path is not None:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    raise RuntimeError("OfficeTempCleanupFailed") from None

    def _process(self, ctx: BatchContext, digest: str, app: str, suffix: str) -> str | None:
        got, error = (
            self._prepared[1]
            if self._prepared is not None and self._prepared[0] == digest
            else self._read_document(digest, app, suffix)
        )
        self._prepared = None
        if error == "OfficeReadFailed" and got is not None and got.status == "failed":
            detected = ctx.conn.execute(
                "SELECT detected_type FROM attachment_text WHERE blob_hash=?", (digest,)
            ).fetchone()
            if detected is not None and detected[0] == "drm_suspect":
                # 설치된 Office로도 열리지 않는 DRM 의심 문서는 다시 시도해도 같다.
                # 읽을 수 없는 보안 문서로 남긴다
                # (v1.2 파일럿 e2e, 2026-11-26). 시간 초과·실행 오류는 지금처럼 항목 실패로 재시도한다.
                got, error = Extracted("protected", "", got.extractor), None
        ctx.conn.execute(
            "UPDATE attachment_text SET status=?,text_md=?,extractor=?,created_at=? WHERE blob_hash=?",
            (
                got.status if got else "failed",
                got.text if got and got.status == "done" else "",
                got.extractor if got else "office-" + app,
                now_utc(),
                digest,
            ),
        )
        _announce(ctx.conn, self.state, digest)
        return error

    def run_batch(self, ctx: BatchContext, cursor: Any | None) -> BatchResult:
        ids = ctx.params.get("mail_ids")
        scope, scope_args = _scope(ids) if ids is not None else ("", ())
        skip_sql, skip_args = self._skip_scope(ctx.conn)
        skipped = self._skipped_hashes(ctx.conn)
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
                    "SELECT blob_hash" + PENDING_SCOPE + scope + skip_sql + " ORDER BY blob_hash LIMIT 1",
                    (str(cursor or ""), *scope_args, *skip_args),
                )
            ]
        if not hashes:
            if ids is not None:
                mark_done(ctx.conn, OFFICE, ids, {ATTACHMENT_TEXT_READY})
            return BatchResult(cursor, 0, True, remaining=0)
        digest = hashes[0]
        row = (
            None
            if digest in skipped
            else ctx.conn.execute(
                "SELECT detected_type FROM attachment_text WHERE blob_hash=?", (digest,)
            ).fetchone()
        )
        if row is not None and _eligible_mails(ctx.conn, self.state, digest):
            # 같은 해시의 다른 이름도 살핀다. Office 종류를 모르는 암호화 파일은 대기를 유지한다.
            candidates = [
                office_format(row[0], r[0])
                for r in ctx.conn.execute(
                    "SELECT filename FROM attachment WHERE blob_hash=? UNION ALL"
                    " SELECT path FROM archive_member WHERE member_hash=? AND status='ok'",
                    (digest, digest),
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
                ctx.conn.execute(
                    "SELECT COUNT(*)" + PENDING_SCOPE + scope + skip_sql,
                    (digest, *scope_args, *skip_args),
                ).fetchone()[0]
            )
        )
        return BatchResult(digest, 1, False, remaining=remaining)
