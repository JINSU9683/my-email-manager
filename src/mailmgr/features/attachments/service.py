"""첨부와 이미지 텍스트화(첨부와 이미지 텍스트화 설계). 수집 모듈의 첨부·본문 이미지 표는 읽기만 한다.

- `attachments.extract`: `mail.triaged`를 받아 등재·기록 전용 메일의 문서 텍스트를 뽑고 이미지 크기로 장식
  여부를 가른다(CPU).
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Collection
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
from mailmgr.core.file_skip import EMPTY_SKIP, SkipRule
from mailmgr.core.jobs import STOP_GRACE_SECONDS, BatchContext, BatchResult, JobInterrupted, call_with_stop
from mailmgr.core.store import BlobStore, now_utc
from mailmgr.features.attachments.adapters.extract import EXTRACTOR_VERSION, Extracted, extract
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
        skip: SkipRule = EMPTY_SKIP,
        skipped: frozenset[str] | None = None,
    ) -> None:
        self.conn = conn
        self.blobs = blobs
        self.state = state
        self.users = users
        self.skip = skip
        self._skipped = skipped
        # 쓰기 트랜잭션 밖에서 미리 읽은 문서 텍스트: (해시, 파일 이름, MIME) → 추출 결과
        self.ready: dict[tuple[str, str | None, str | None], Extracted] = {}

    def _skipped_hashes(self) -> frozenset[str]:
        if self._skipped is None:
            self._skipped = self.skip.skipped_hashes(self.conn)
        return self._skipped

    def prepare_mail(
        self, mail_id: int, stop_requested: Callable[[], bool], grace: float = STOP_GRACE_SECONDS
    ) -> None:
        """process_mail이 읽을 문서를 미리 추출한다(읽기 연결). 파일 하나마다 멈춤 요청을 확인한다."""
        if self.state(self.conn, mail_id) not in ELIGIBLE:
            return
        skipped = self._skipped_hashes()
        for ref in mail_blobs(self.conn, mail_id):
            if stop_requested():
                raise JobInterrupted()
            if ref.blob_hash in skipped:
                continue
            key = (ref.blob_hash, ref.filename, ref.mime)
            if key in self.ready:
                continue
            row = self.conn.execute(
                "SELECT extractor_version FROM attachment_text WHERE blob_hash = ?", (ref.blob_hash,)
            ).fetchone()
            if row is not None and int(row[0]) >= EXTRACTOR_VERSION:
                continue
            try:
                data = self.blobs.read(ref.blob_hash)
                detected = sniff(data, ref.filename)
                # process_mail과 같은 규칙: 이미지로 읽을 파일은 문서 추출을 하지 않는다.
                if detected == "image" or (ref.kind == "image" and detected == "unknown"):
                    continue
                # 큰 문서 하나가 오래 걸려도 멈춤 요청 뒤 grace초 안에 끊는다(그 메일은 쓰지 않음).
                self.ready[key] = call_with_stop(
                    partial(extract, data, ref.filename, ref.mime), stop_requested, grace=grace
                )
            except Exception:  # noqa: S112 - 저장 단계가 같은 파일을 다시 읽고 실패를 항목에 기록한다
                continue

    def process_mail(self, mail_id: int) -> int:
        """새로 처리한 해시 수."""
        if self.state(self.conn, mail_id) not in ELIGIBLE:
            return 0
        skipped = self._skipped_hashes()
        done = 0
        for ref in mail_blobs(self.conn, mail_id):
            if ref.blob_hash in skipped:
                continue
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
        got = self.ready.pop((ref.blob_hash, ref.filename, ref.mime), None)
        if got is None:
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


def extraction_pending(
    skip: SkipRule | None = None,
    *,
    conn: sqlite3.Connection | None = None,
    skipped: Collection[str] | None = None,
) -> tuple[str, tuple[Any, ...]]:
    receipt, args = unfinished(EXTRACT, {MAIL_TRIAGED}, str(EXTRACTOR_VERSION))
    skip_set: frozenset[str] = frozenset()
    if skipped is not None:
        skip_set = frozenset(skipped)
    elif skip is not None and skip.extensions and conn is not None:
        skip_set = skip.skipped_hashes(conn)

    if skip_set:
        return (
            "EXISTS (SELECT 1 FROM (SELECT blob_hash FROM body_image WHERE mail_id=m.id UNION"  # noqa: S608
            " SELECT blob_hash FROM attachment WHERE mail_id=m.id AND is_inline=0 AND blob_hash IS NOT NULL)"
            " refs WHERE NOT EXISTS (SELECT 1 FROM image i WHERE i.blob_hash=refs.blob_hash)"
            " AND NOT EXISTS (SELECT 1 FROM attachment_text t WHERE t.blob_hash=refs.blob_hash"
            " AND t.extractor_version>=?)"
            " AND refs.blob_hash NOT IN (SELECT value FROM json_each(?))) AND (" + receipt + ")",
            (EXTRACTOR_VERSION, json.dumps(sorted(skip_set)), *args),
        )
    if skip is not None and skip.extensions and conn is None and skipped is None:
        # conn 없이 SkipRule만 넘긴 호출자를 위한 이름 확장자 SQL 대체
        exts = sorted(skip.extensions)
        name_checks = " OR ".join("lower(a.filename) LIKE ?" for _ in exts)
        like_args = tuple(f"%.{ext}" for ext in exts)
        return (
            "EXISTS (SELECT 1 FROM (SELECT blob_hash FROM body_image WHERE mail_id=m.id UNION"  # noqa: S608
            " SELECT a.blob_hash FROM attachment a WHERE a.mail_id=m.id AND a.is_inline=0"
            f" AND a.blob_hash IS NOT NULL AND NOT (a.filename IS NOT NULL AND ({name_checks}))) refs"
            " WHERE NOT EXISTS (SELECT 1 FROM image i WHERE i.blob_hash=refs.blob_hash)"
            " AND NOT EXISTS (SELECT 1 FROM attachment_text t WHERE t.blob_hash=refs.blob_hash"
            " AND t.extractor_version>=?)) AND (" + receipt + ")",
            (*like_args, EXTRACTOR_VERSION, *args),
        )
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

    def __init__(
        self,
        blobs: BlobStore,
        mail_state: MailState,
        batch_size: int = 100,
        *,
        stop_grace: float = STOP_GRACE_SECONDS,
        skip: SkipRule | Callable[[], SkipRule] = EMPTY_SKIP,
    ) -> None:
        self.blobs = blobs
        self.mail_state = mail_state
        self.batch_size = batch_size
        self.stop_grace = stop_grace
        self._skip_source = skip
        self._skipped: frozenset[str] | None = None
        self._rule: SkipRule | None = None
        self._extractor: Extractor | None = None
        self._upgrade_done = False
        self._reopened_done = False

    def finish(self) -> None:
        self._extractor = None
        self._skipped = None
        self._rule = None
        self._upgrade_done = False
        self._reopened_done = False

    def _snapshot_skip(self, conn: sqlite3.Connection) -> tuple[SkipRule, frozenset[str]]:
        if self._rule is None or self._skipped is None:
            self._rule = self._skip_source() if callable(self._skip_source) else self._skip_source
            self._skipped = self._rule.skipped_hashes(conn)
        return self._rule, self._skipped

    def _pending(self, conn: sqlite3.Connection) -> tuple[str, tuple[Any, ...]]:
        _, skipped = self._snapshot_skip(conn)
        return extraction_pending(skipped=skipped)

    def _handler(self, conn: sqlite3.Connection) -> Extractor:
        rule, skipped = self._snapshot_skip(conn)
        if self._extractor is None:
            # 수집 표는 단계 실행 동안 고정된다. 새 해시마다 첨부 전체를 다시 훑지 않는다.
            users: dict[str, list[int]] = {}
            for mid, digest in conn.execute(
                "SELECT mail_id,blob_hash FROM attachment WHERE blob_hash IS NOT NULL UNION"
                " SELECT mail_id,blob_hash FROM body_image ORDER BY mail_id"
            ):
                users.setdefault(digest, []).append(mid)
            self._extractor = Extractor(
                conn, self.blobs, self.mail_state, users=users, skip=rule, skipped=skipped
            )
        self._extractor.conn = conn
        return self._extractor

    def _reopened(self, conn: sqlite3.Connection, cursor: Any | None) -> list[int]:
        """다시 허용된 확장자 등 완료 기록이 열린 대상 메일을 찾는다."""
        has_status = (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type IN ('table','view') AND name='mail_status'"
            ).fetchone()
            is not None
        )
        if not has_status:
            return []
        predicate, args = self._pending(conn)
        after = int((cursor or {}).get("reopened", 0)) if isinstance(cursor, dict) else 0
        return [
            int(row[0])
            for row in conn.execute(
                "SELECT m.id FROM mail m JOIN mail_status s ON s.mail_id=m.id"  # noqa: S608
                " WHERE s.state IN ('indexed','record_only') AND m.id>? AND ("
                + predicate
                + ") ORDER BY m.id LIMIT ?",
                (after, *args, self.batch_size),
            )
        ]

    def prepare_batch(self, ctx: BatchContext, cursor: Any | None) -> None:
        """이번 묶음 메일의 문서를 쓰기 트랜잭션 밖에서 미리 추출한다. 고르는 규칙은 run_batch와 같다."""
        extractor = self._handler(ctx.conn)
        extractor.ready.clear()
        pending = self._pending(ctx.conn)
        if "mail_ids" in ctx.params and not ctx.params.get("retry_failed"):
            targets = unfinished_ids(ctx.conn, pending, ctx.params["mail_ids"], self.batch_size)
        elif ctx.params.get("retry_failed"):
            refs = ctx.failed_items("attachments.extract", str(cursor or ""), self.batch_size)
            targets = [int(ref.split(":")[1]) for ref in refs]
        else:
            targets = [] if self._upgrade_done else [int(row[0]) for row in self._upgrades(ctx.conn, cursor)]
            if not targets and not self._reopened_done:
                targets = self._reopened(ctx.conn, cursor)
            if not targets:
                page = fetch(ctx.conn, SUBSCRIBER, {MAIL_TRIAGED}, limit=self.batch_size)
                targets = [
                    mid
                    for mid in dict.fromkeys(int(e.payload["mail_id"]) for e in page.events)
                    if unfinished_ids(ctx.conn, pending, [mid])
                ]
        for mid in targets:
            extractor.prepare_mail(mid, ctx.stop_requested, self.stop_grace)

    def _upgrades(self, conn: sqlite3.Connection, cursor: Any | None) -> list[sqlite3.Row]:
        _, skipped = self._snapshot_skip(conn)
        after = int((cursor or {}).get("upgrade", 0)) if isinstance(cursor, dict) else 0
        if skipped:
            return conn.execute(
                "SELECT DISTINCT a.mail_id"  # noqa: S608
                + UPGRADE_SCOPE
                + " AND a.blob_hash NOT IN (SELECT value FROM json_each(?)) ORDER BY a.mail_id LIMIT ?",
                (EXTRACTOR_VERSION, after, json.dumps(sorted(skipped)), self.batch_size),
            ).fetchall()
        return conn.execute(
            "SELECT DISTINCT a.mail_id" + UPGRADE_SCOPE + " ORDER BY a.mail_id LIMIT ?",
            (EXTRACTOR_VERSION, after, self.batch_size),
        ).fetchall()

    def run_batch(self, ctx: BatchContext, cursor: Any | None) -> BatchResult:
        try:
            return self._run_batch(ctx, cursor)
        finally:
            if self._extractor is not None:
                self._extractor.ready.clear()

    def _run_batch(self, ctx: BatchContext, cursor: Any | None) -> BatchResult:
        pending = self._pending(ctx.conn)
        if "mail_ids" in ctx.params and not ctx.params.get("retry_failed"):
            ids = ctx.params["mail_ids"]
            targets = unfinished_ids(ctx.conn, pending, ids, self.batch_size)
            for mid in targets:
                ctx.isolate(EXTRACT, f"mail:{mid}", partial(self._handler(ctx.conn).process_mail, mid))
            mark_done(ctx.conn, EXTRACT, targets, {MAIL_TRIAGED}, str(EXTRACTOR_VERSION))
            remaining = len(unfinished_ids(ctx.conn, pending, ids))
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
        old = [] if self._upgrade_done else self._upgrades(ctx.conn, cursor)
        if old:
            for row in old:
                ctx.isolate(EXTRACT, f"mail:{row[0]}", partial(self._handler(ctx.conn).process_mail, row[0]))
            _, skipped = self._snapshot_skip(ctx.conn)
            if skipped:
                remaining = int(
                    ctx.conn.execute(
                        "SELECT COUNT(DISTINCT a.mail_id)"  # noqa: S608
                        + UPGRADE_SCOPE
                        + " AND a.blob_hash NOT IN (SELECT value FROM json_each(?))",
                        (EXTRACTOR_VERSION, old[-1][0], json.dumps(sorted(skipped))),
                    ).fetchone()[0]
                )
            else:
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
        reopened = [] if self._reopened_done else self._reopened(ctx.conn, cursor)
        if reopened:
            for mid in reopened:
                ctx.isolate(EXTRACT, f"mail:{mid}", partial(self._handler(ctx.conn).process_mail, mid))
            mark_done(ctx.conn, EXTRACT, reopened, {MAIL_TRIAGED}, str(EXTRACTOR_VERSION))
            return BatchResult(
                {"reopened": reopened[-1]},
                len(reopened),
                False,
                remaining=pending_count(ctx.conn, SUBSCRIBER, {MAIL_TRIAGED}),
            )
        self._reopened_done = True
        before = cursor_of(ctx.conn, SUBSCRIBER)
        page = fetch(ctx.conn, SUBSCRIBER, {MAIL_TRIAGED}, limit=self.batch_size)
        for mid in dict.fromkeys(int(e.payload["mail_id"]) for e in page.events):
            if not unfinished_ids(ctx.conn, pending, [mid]):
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
