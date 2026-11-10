"""첨부와 이미지 텍스트화(첨부와 이미지 텍스트화 설계). 수집 모듈의 첨부·본문 이미지 표는 읽기만 한다.

- `attachments.extract`: `mail.triaged`를 받아 등재·기록 전용 메일의 문서 텍스트를 뽑고 이미지 크기로 장식
  여부를 가른다(CPU).
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from typing import Any

from mailmgr.core.events import (
    ATTACHMENT_TEXT_READY,
    MAIL_TRIAGED,
    advance,
    cursor_of,
    fetch,
    mark_done,
    pending_count,
    publish,
    unfinished,
    unfinished_ids,
)
from mailmgr.core.jobs import BatchContext, BatchResult
from mailmgr.core.store import BlobStore, now_utc
from mailmgr.features.attachments.adapters.extract import EXTRACTOR_VERSION, extract
from mailmgr.features.attachments.adapters.images import image_size
from mailmgr.features.attachments.adapters.sniff import sniff
from mailmgr.features.attachments.domain.rules import is_decorative, kind_of

EXTRACT = "attachments.extract"
SUBSCRIBER = "attachments"
ELIGIBLE = frozenset({"indexed", "record_only"})
MailState = Callable[[sqlite3.Connection, int], str | None]


@dataclass(frozen=True)
class BlobRef:
    blob_hash: str
    kind: str  # image · document · other
    filename: str | None
    mime: str | None


def mail_blobs(conn: sqlite3.Connection, mail_id: int) -> list[BlobRef]:
    """메일의 본문 이미지와 목록에 보이는 첨부(숨김·본문 참조 첨부 제외). 해시마다 한 번."""
    refs: dict[str, BlobRef] = {}
    for r in conn.execute("SELECT blob_hash FROM body_image WHERE mail_id = ? ORDER BY seq", (mail_id,)):
        refs.setdefault(str(r[0]), BlobRef(str(r[0]), "image", None, None))
    for r in conn.execute(
        "SELECT a.blob_hash, a.filename, a.mime FROM attachment a WHERE a.mail_id = ? AND a.is_inline = 0"
        " AND a.blob_hash IS NOT NULL AND NOT EXISTS (SELECT 1 FROM body_image bi"
        " WHERE bi.mail_id = a.mail_id AND bi.blob_hash = a.blob_hash) ORDER BY a.ordinal",
        (mail_id,),
    ):
        h = str(r["blob_hash"])
        refs.setdefault(h, BlobRef(h, kind_of(r["filename"], r["mime"]), r["filename"], r["mime"]))
    return list(refs.values())


def mails_using(conn: sqlite3.Connection, blob_hash: str) -> list[int]:
    return [
        int(r[0])
        for r in conn.execute(
            "SELECT mail_id FROM body_image WHERE blob_hash = ? UNION"
            " SELECT mail_id FROM attachment WHERE blob_hash = ? ORDER BY 1",
            (blob_hash, blob_hash),
        )
    ]


def _eligible_mails(conn: sqlite3.Connection, state: MailState, blob_hash: str) -> list[int]:
    return [m for m in mails_using(conn, blob_hash) if state(conn, m) in ELIGIBLE]


def _announce(
    conn: sqlite3.Connection,
    state: MailState,
    blob_hash: str,
    mail_ids: list[int] | None = None,
) -> None:
    """결과가 생긴 해시를 쓰는 메일마다 `attachment.text_ready`를 발행한다(메일 Markdown이 받는다)."""
    eligible = (
        _eligible_mails(conn, state, blob_hash)
        if mail_ids is None
        else [mid for mid in mail_ids if state(conn, mid) in ELIGIBLE]
    )
    for m in eligible:
        publish(conn, ATTACHMENT_TEXT_READY, {"mail_id": m, "blob_hash": blob_hash})


# --- 추출 -----------------------------------------------------------------------------------------
class Extractor:
    def __init__(
        self,
        conn: sqlite3.Connection,
        blobs: BlobStore,
        state: MailState,
        *,
        users: dict[str, list[int]] | None = None,
    ) -> None:
        self.conn = conn
        self.blobs = blobs
        self.state = state
        self.users = users

    def process_mail(self, mail_id: int) -> int:
        """새로 처리한 해시 수."""
        if self.state(self.conn, mail_id) not in ELIGIBLE:
            return 0
        done = 0
        for ref in mail_blobs(self.conn, mail_id):
            # MIME·확장자가 이미지라고 해도 Office/PDF 서명이 있으면 문서로 읽는다.
            if ref.kind == "image":
                data = self.blobs.read(ref.blob_hash)
                detected = sniff(data, ref.filename)
                changed = (
                    self._image(ref, data) if detected in {"image", "unknown"} else self._document(ref, data)
                )
            else:
                changed = self._document(ref)
            if changed:
                _announce(
                    self.conn,
                    self.state,
                    ref.blob_hash,
                    self.users.get(ref.blob_hash, []) if self.users is not None else None,
                )
                done += 1
        return done

    def _image(self, ref: BlobRef, data: bytes | None = None) -> bool:
        if self.conn.execute("SELECT 1 FROM image WHERE blob_hash = ?", (ref.blob_hash,)).fetchone():
            return False
        size = image_size(data if data is not None else self.blobs.read(ref.blob_hash))
        if size is None:
            status, w, h = "unsupported", None, None
        else:
            w, h = size
            status = "ok"
        self.conn.execute(
            "INSERT INTO image (blob_hash, status, width, height, is_decorative) VALUES (?, ?, ?, ?, ?)",
            (ref.blob_hash, status, w, h, int(w is not None and h is not None and is_decorative(w, h))),
        )
        return True

    def _document(self, ref: BlobRef, data: bytes | None = None) -> bool:
        row = self.conn.execute(
            "SELECT extractor_version FROM attachment_text WHERE blob_hash = ?", (ref.blob_hash,)
        ).fetchone()
        if row is not None and int(row[0]) >= EXTRACTOR_VERSION:
            return False
        content = data if data is not None else self.blobs.read(ref.blob_hash)
        if sniff(content, ref.filename) == "image":
            return self._image(ref, content)
        got = extract(content, ref.filename, ref.mime)
        self.conn.execute(
            "INSERT INTO attachment_text (blob_hash, status, text_md, extractor, extractor_version,"
            " created_at, detected_type) VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(blob_hash) DO UPDATE SET"
            " status = excluded.status, text_md = excluded.text_md, extractor = excluded.extractor,"
            " extractor_version = excluded.extractor_version,"
            " created_at = excluded.created_at, detected_type = excluded.detected_type",
            (
                ref.blob_hash,
                got.status,
                got.text,
                got.extractor,
                EXTRACTOR_VERSION,
                now_utc(),
                got.detected_type,
            ),
        )
        return True


UPGRADE_SCOPE = (
    " FROM attachment a JOIN attachment_text t ON t.blob_hash=a.blob_hash"
    " WHERE t.extractor_version<? AND a.mail_id>?"
)


def extraction_pending() -> tuple[str, tuple[Any, ...]]:
    receipt, args = unfinished(EXTRACT, {MAIL_TRIAGED}, str(EXTRACTOR_VERSION))
    return (
        "EXISTS (SELECT 1 FROM (SELECT blob_hash FROM body_image WHERE mail_id=m.id UNION"  # noqa: S608
        " SELECT blob_hash FROM attachment WHERE mail_id=m.id AND is_inline=0 AND blob_hash IS NOT NULL) refs"
        " WHERE NOT EXISTS (SELECT 1 FROM image i WHERE i.blob_hash=refs.blob_hash)"
        " AND NOT EXISTS (SELECT 1 FROM attachment_text t WHERE t.blob_hash=refs.blob_hash"
        " AND t.extractor_version>=?)) AND (" + receipt + ")",
        (EXTRACTOR_VERSION, *args),
    )


class ExtractJob:
    """`mail.triaged`를 받아 등재·기록 전용 메일의 첨부 텍스트와 이미지 크기를 처리한다."""

    kind = EXTRACT

    def __init__(self, blobs: BlobStore, mail_state: MailState, batch_size: int = 100) -> None:
        self.blobs = blobs
        self.mail_state = mail_state
        self.batch_size = batch_size
        self._extractor: Extractor | None = None
        self._upgrade_done = False

    def finish(self) -> None:
        self._extractor = None
        self._upgrade_done = False

    def _handler(self, conn: sqlite3.Connection) -> Extractor:
        if self._extractor is None:
            # 수집 표는 단계 실행 동안 고정된다. 새 해시마다 첨부 전체를 다시 훑지 않는다.
            users: dict[str, list[int]] = {}
            for mid, digest in conn.execute(
                "SELECT mail_id,blob_hash FROM attachment WHERE blob_hash IS NOT NULL UNION"
                " SELECT mail_id,blob_hash FROM body_image ORDER BY mail_id"
            ):
                users.setdefault(digest, []).append(mid)
            self._extractor = Extractor(conn, self.blobs, self.mail_state, users=users)
        return self._extractor

    def run_batch(self, ctx: BatchContext, cursor: Any | None) -> BatchResult:
        if "mail_ids" in ctx.params and not ctx.params.get("retry_failed"):
            ids = ctx.params["mail_ids"]
            targets = unfinished_ids(ctx.conn, extraction_pending(), ids, self.batch_size)
            for mid in targets:
                ctx.isolate(EXTRACT, f"mail:{mid}", partial(self._handler(ctx.conn).process_mail, mid))
            mark_done(ctx.conn, EXTRACT, targets, {MAIL_TRIAGED}, str(EXTRACTOR_VERSION))
            remaining = len(unfinished_ids(ctx.conn, extraction_pending(), ids))
            return BatchResult(None, len(targets), remaining == 0, remaining=remaining)
        if ctx.params.get("retry_failed"):
            refs = ctx.failed_items("attachments.extract", str(cursor or ""), self.batch_size)
            for ref in refs:
                ctx.isolate(
                    "attachments.extract",
                    ref,
                    partial(self._handler(ctx.conn).process_mail, int(ref.split(":")[1])),
                )
            after = refs[-1] if refs else str(cursor or "")
            return BatchResult(
                after, len(refs), not refs, remaining=ctx.failed_count("attachments.extract", after)
            )
        # 이벤트를 이미 지난 이전 판의 결과도 버전 증가 때 다시 검사한다.
        old = (
            []
            if self._upgrade_done
            else ctx.conn.execute(
                "SELECT DISTINCT a.mail_id" + UPGRADE_SCOPE + " ORDER BY a.mail_id LIMIT ?",
                (
                    EXTRACTOR_VERSION,
                    int((cursor or {}).get("upgrade", 0)) if isinstance(cursor, dict) else 0,
                    self.batch_size,
                ),
            ).fetchall()
        )
        if old:
            for row in old:
                ctx.isolate(EXTRACT, f"mail:{row[0]}", partial(self._handler(ctx.conn).process_mail, row[0]))
            remaining = int(
                ctx.conn.execute(
                    "SELECT COUNT(DISTINCT a.mail_id)" + UPGRADE_SCOPE, (EXTRACTOR_VERSION, old[-1][0])
                ).fetchone()[0]
            )
            return BatchResult(
                {"upgrade": old[-1][0]},
                len(old),
                False,
                remaining=remaining + pending_count(ctx.conn, SUBSCRIBER, {MAIL_TRIAGED}),
            )
        self._upgrade_done = True
        before = cursor_of(ctx.conn, SUBSCRIBER)
        page = fetch(ctx.conn, SUBSCRIBER, {MAIL_TRIAGED}, limit=self.batch_size)
        for mid in dict.fromkeys(int(e.payload["mail_id"]) for e in page.events):
            if not unfinished_ids(ctx.conn, extraction_pending(), [mid]):
                continue
            ctx.isolate(
                "attachments.extract", f"mail:{mid}", partial(self._handler(ctx.conn).process_mail, mid)
            )
            mark_done(ctx.conn, EXTRACT, [mid], {MAIL_TRIAGED}, str(EXTRACTOR_VERSION))
        if page.scanned_to:
            advance(ctx.conn, SUBSCRIBER, page.scanned_to)
        return BatchResult(
            cursor=page.scanned_to,
            processed=len(page.events),
            done=page.scanned_to <= before,
            remaining=pending_count(ctx.conn, SUBSCRIBER, {MAIL_TRIAGED}),
        )


# --- 비전·요약 ------------------------------------------------------------------------------------
