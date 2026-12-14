"""첨부와 이미지 텍스트화(첨부와 이미지 텍스트화 설계). 수집 모듈의 첨부·본문 이미지 표는 읽기만 한다.

- `attachments.extract`: `mail.triaged`를 받아 등재·기록 전용 메일의 문서 텍스트를 뽑고 이미지 크기로 장식
  여부를 가른다(CPU).
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable, Collection, Sequence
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
from mailmgr.core.file_skip import EMPTY_SKIP, SKIP_MARKER, SkipRule
from mailmgr.core.jobs import STOP_GRACE_SECONDS, BatchContext, BatchResult, JobInterrupted, call_with_stop
from mailmgr.core.store import BlobStore, now_utc
from mailmgr.features.attachments.adapters.archive import (
    ARCHIVE_KINDS,
    ARCHIVE_OPENER_VERSION,
    open_archive,
)
from mailmgr.features.attachments.adapters.extract import EXTRACTOR_VERSION, Extracted, extract
from mailmgr.features.attachments.adapters.images import image_size
from mailmgr.features.attachments.adapters.sniff import sniff
from mailmgr.features.attachments.domain.archive_rules import (
    DEFAULT_LIMITS,
    Listing,
    select_members,
)
from mailmgr.features.attachments.domain.rules import is_decorative, kind_of

EXTRACT = "attachments.extract"
SUBSCRIBER = "attachments"
ELIGIBLE = frozenset({"indexed", "record_only"})
ARCHIVE_BACKFILL_SETTING = "archive.backfill_opener_version"
MailState = Callable[[sqlite3.Connection, int], str | None]

MEMBER_STATUS_LABELS: dict[str, str] = {
    "encrypted": "암호 걸림",
    "too_large": "너무 큼",
    "failed": "열지 못함",
    "not_selected": "압축 안 처리 수 넘음",
    "nested": "안의 압축",
}


def _human_size(size: int | None) -> str:
    if size is None:
        return "—"
    if size < 1024:
        return f"{size}B"
    if size < 1024 * 1024:
        return f"{max(1, round(size / 1024))}KB"
    return f"{size / (1024 * 1024):.1f}MB"


def format_archive_listing(
    listing_status: str,
    members: Sequence[tuple[str, int | None, str]],
    skip: SkipRule = EMPTY_SKIP,
) -> str:
    """압축 첨부 자체의 `attachment_text.text_md`: 안 파일 경로·크기·상태 표."""
    if not members:
        return {
            "encrypted": "암호 걸림",
            "too_large": "너무 큼",
            "failed": "열지 못함",
        }.get(listing_status, "(빈 압축)")
    lines = ["| 경로 | 크기 | 상태 |", "|---|---|---|"]
    for path, size, status in members:
        safe_path = path.replace("|", "\\|")
        if status in {"ok", "not_selected"} and skip.name_skipped(path):
            label = SKIP_MARKER
        else:
            label = MEMBER_STATUS_LABELS.get(status, "")
        lines.append(f"| {safe_path} | {_human_size(size)} | {label} |")
    return "\n".join(lines)


@dataclass(frozen=True)
class _StoredMember:
    ordinal: int
    path: str
    size: int | None
    status: str


def recompute_archive_selections(conn: sqlite3.Connection, skip: SkipRule) -> int:
    """거르기 설정이 바뀐 뒤 모든 열린 압축의 안 파일 5개 선택을 다시 계산한다(바이트를 다시 읽지 않는다)."""
    has_archive = (
        conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='archive'").fetchone()
        is not None
    )
    if not has_archive:
        return 0
    changed = 0
    archives = conn.execute("SELECT blob_hash, status FROM archive").fetchall()
    for arc in archives:
        archive_hash = str(arc["blob_hash"])
        archive_status = str(arc["status"])
        rows = [
            _StoredMember(int(r["ordinal"]), str(r["path"]), r["size"], str(r["status"]))
            for r in conn.execute(
                "SELECT ordinal, path, size, status FROM archive_member WHERE archive_hash=?"
                " ORDER BY ordinal",
                (archive_hash,),
            )
        ]
        selected = select_members(
            rows,
            skip.name_skipped,
            DEFAULT_LIMITS.selected,
            eligible_statuses=("ok", "not_selected"),
        )
        updated_rows: list[tuple[str, int | None, str]] = []
        arc_changed = False
        for row in rows:
            new_status = row.status
            if row.status in {"ok", "not_selected"}:
                new_status = "ok" if row.ordinal in selected else "not_selected"
                if new_status != row.status:
                    conn.execute(
                        "UPDATE archive_member SET status=? WHERE archive_hash=? AND ordinal=?",
                        (new_status, archive_hash, row.ordinal),
                    )
                    changed += 1
                    arc_changed = True
            updated_rows.append((row.path, row.size, new_status))
        new_text = format_archive_listing(archive_status, updated_rows, skip)
        current = conn.execute(
            "SELECT text_md FROM attachment_text WHERE blob_hash=?", (archive_hash,)
        ).fetchone()
        if arc_changed or (current is not None and current[0] != new_text):
            conn.execute(
                "UPDATE attachment_text SET text_md=? WHERE blob_hash=?",
                (new_text, archive_hash),
            )
    return changed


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
            " SELECT mail_id FROM attachment WHERE blob_hash = ? UNION"
            " SELECT a.mail_id FROM attachment a JOIN archive_member m ON m.archive_hash = a.blob_hash"
            " WHERE a.is_inline = 0 AND m.member_hash = ? AND m.status = 'ok'"
            " ORDER BY 1",
            (blob_hash, blob_hash, blob_hash),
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
        # 쓰기 트랜잭션 밖에서 미리 연 압축: (해시, 파일 이름) → 목록·바이트
        self.ready_archives: dict[tuple[str, str | None], Listing] = {}

    def _skipped_hashes(self) -> frozenset[str]:
        if self._skipped is None:
            self._skipped = self.skip.skipped_hashes(self.conn)
        return self._skipped

    def _needs_archive_reopen(self, blob_hash: str, detected: str) -> bool:
        if detected not in ARCHIVE_KINDS:
            return False
        arc = self.conn.execute(
            "SELECT opener_version FROM archive WHERE blob_hash = ?", (blob_hash,)
        ).fetchone()
        if arc is not None:
            return int(arc[0]) < ARCHIVE_OPENER_VERSION
        row = self.conn.execute(
            "SELECT status, extractor_version FROM attachment_text WHERE blob_hash = ?", (blob_hash,)
        ).fetchone()
        if row is None:
            return True
        return str(row["status"]) == "unsupported" or int(row["extractor_version"]) < EXTRACTOR_VERSION

    def _mail_selected_members(self, mail_id: int) -> list[BlobRef]:
        """메일에 붙은 이미 열린 압축의 선택된(`status='ok'`) 안 파일."""
        refs: dict[str, BlobRef] = {}
        for r in self.conn.execute(
            "SELECT m.member_hash, m.path FROM attachment a"
            " JOIN archive_member m ON m.archive_hash = a.blob_hash"
            " WHERE a.mail_id = ? AND a.is_inline = 0 AND m.status = 'ok' AND m.member_hash IS NOT NULL"
            " ORDER BY a.ordinal, m.ordinal",
            (mail_id,),
        ):
            h = str(r["member_hash"])
            path = str(r["path"])
            refs.setdefault(h, BlobRef(h, kind_of(path, None), path, None))
        return list(refs.values())

    def _prepare_document_bytes(
        self,
        blob_hash: str,
        filename: str | None,
        mime: str | None,
        kind: str,
        data: bytes,
        stop_requested: Callable[[], bool],
        grace: float,
    ) -> None:
        key = (blob_hash, filename, mime)
        if key in self.ready:
            return
        row = self.conn.execute(
            "SELECT extractor_version FROM attachment_text WHERE blob_hash = ?", (blob_hash,)
        ).fetchone()
        if row is not None and int(row[0]) >= EXTRACTOR_VERSION:
            return
        detected = sniff(data, filename)
        if detected == "image" or (kind == "image" and detected == "unknown") or detected in ARCHIVE_KINDS:
            return
        self.ready[key] = call_with_stop(partial(extract, data, filename, mime), stop_requested, grace=grace)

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
                "SELECT status, extractor_version FROM attachment_text WHERE blob_hash = ?",
                (ref.blob_hash,),
            ).fetchone()
            arc = self.conn.execute(
                "SELECT opener_version FROM archive WHERE blob_hash = ?", (ref.blob_hash,)
            ).fetchone()
            already_doc = (
                row is not None
                and int(row["extractor_version"]) >= EXTRACTOR_VERSION
                and str(row["status"]) != "unsupported"
                and (arc is None or int(arc[0]) >= ARCHIVE_OPENER_VERSION)
            )
            if already_doc:
                continue
            try:
                data = self.blobs.read(ref.blob_hash)
                detected = sniff(data, ref.filename)
                if detected in ARCHIVE_KINDS:
                    if not self._needs_archive_reopen(ref.blob_hash, detected):
                        continue
                    arc_key = (ref.blob_hash, ref.filename)
                    if arc_key not in self.ready_archives:
                        listing = open_archive(data, detected, ref.filename, stop=stop_requested)
                        self.ready_archives[arc_key] = listing
                    else:
                        listing = self.ready_archives[arc_key]
                    selected = select_members(
                        listing.members, self.skip.name_skipped, DEFAULT_LIMITS.selected
                    )
                    for m in listing.members:
                        if stop_requested():
                            raise JobInterrupted()
                        if m.ordinal not in selected or m.data is None:
                            continue
                        mh = hashlib.sha256(m.data).hexdigest()
                        if mh in skipped or self.skip.name_skipped(m.path):
                            continue
                        self._prepare_document_bytes(
                            mh, m.path, None, kind_of(m.path, None), m.data, stop_requested, grace
                        )
                    continue
                if row is not None and int(row["extractor_version"]) >= EXTRACTOR_VERSION:
                    continue
                # process_mail과 같은 규칙: 이미지로 읽을 파일은 문서 추출을 하지 않는다.
                if detected == "image" or (ref.kind == "image" and detected == "unknown"):
                    continue
                # 큰 문서 하나가 오래 걸려도 멈춤 요청 뒤 grace초 안에 끊는다(그 메일은 쓰지 않음).
                self.ready[key] = call_with_stop(
                    partial(extract, data, ref.filename, ref.mime), stop_requested, grace=grace
                )
            except JobInterrupted:
                raise
            except Exception:  # noqa: S112 - 저장 단계가 같은 파일을 다시 읽고 실패를 항목에 기록한다
                continue
        # 선택 변경으로 새로 ok가 된 기존 압축 안 파일도 미리 추출한다.
        for mref in self._mail_selected_members(mail_id):
            if stop_requested():
                raise JobInterrupted()
            if mref.blob_hash in skipped or self.skip.name_skipped(mref.filename):
                continue
            try:
                mdata = self.blobs.read(mref.blob_hash)
                self._prepare_document_bytes(
                    mref.blob_hash, mref.filename, None, mref.kind, mdata, stop_requested, grace
                )
            except JobInterrupted:
                raise
            except Exception:  # noqa: S112
                continue

    def _process_member_ref(
        self, ref: BlobRef, data: bytes | None = None, *, mail_ids: list[int] | None = None
    ) -> bool:
        if ref.kind == "image":
            content = data if data is not None else self.blobs.read(ref.blob_hash)
            detected = sniff(content, ref.filename)
            changed = (
                self._image(ref, content)
                if detected in {"image", "unknown"}
                else self._document(ref, content, allow_archive=False)
            )
        else:
            changed = self._document(ref, data, allow_archive=False)
        if changed:
            _announce(self.conn, self.state, ref.blob_hash, mail_ids)
        return changed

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
                    self.users.get(ref.blob_hash) if self.users is not None else None,
                )
                done += 1
        # 압축 안 선택된(status='ok') 파일 처리(새로 연 압축과 선택이 바뀐 기존 압축 모두)
        for mref in self._mail_selected_members(mail_id):
            if mref.blob_hash in skipped or self.skip.name_skipped(mref.filename):
                continue
            if self._process_member_ref(mref):
                done += 1
        return done

    def _archive(self, ref: BlobRef, content: bytes, kind: str) -> bool:
        if not self._needs_archive_reopen(ref.blob_hash, kind):
            return False
        listing = self.ready_archives.pop((ref.blob_hash, ref.filename), None)
        if listing is None:
            listing = open_archive(content, kind, ref.filename)
        selected = select_members(listing.members, self.skip.name_skipped, DEFAULT_LIMITS.selected)
        now = now_utc()
        self.conn.execute(
            "INSERT INTO archive (blob_hash, kind, status, depth, member_count, opener_version, created_at)"
            " VALUES (?, ?, ?, 0, ?, ?, ?) ON CONFLICT(blob_hash) DO UPDATE SET"
            " kind = excluded.kind, status = excluded.status, depth = excluded.depth,"
            " member_count = excluded.member_count, opener_version = excluded.opener_version,"
            " created_at = excluded.created_at",
            (ref.blob_hash, listing.kind, listing.status, len(listing.members), ARCHIVE_OPENER_VERSION, now),
        )
        self.conn.execute("DELETE FROM archive_member WHERE archive_hash = ?", (ref.blob_hash,))
        listing_rows: list[tuple[str, int | None, str]] = []
        selected_payloads: list[tuple[BlobRef, bytes]] = []
        for m in listing.members:
            if m.status == "ok" and m.data is not None:
                member_hash = self.blobs.put(m.data)
                stored_status = "ok" if m.ordinal in selected else "not_selected"
                if stored_status == "ok":
                    selected_payloads.append(
                        (BlobRef(member_hash, kind_of(m.path, None), m.path, None), m.data)
                    )
            else:
                member_hash = None
                stored_status = m.status
            self.conn.execute(
                "INSERT INTO archive_member (archive_hash, ordinal, path, member_hash, size, status)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (ref.blob_hash, m.ordinal, m.path, member_hash, m.size, stored_status),
            )
            listing_rows.append((m.path, m.size, stored_status))
        listing_md = format_archive_listing(listing.status, listing_rows, self.skip)
        self.conn.execute(
            "INSERT INTO attachment_text (blob_hash, status, text_md, extractor, extractor_version,"
            " created_at, detected_type) VALUES (?, 'done', ?, ?, ?, ?, ?) ON CONFLICT(blob_hash) DO UPDATE"
            " SET status = excluded.status, text_md = excluded.text_md, extractor = excluded.extractor,"
            " extractor_version = excluded.extractor_version,"
            " created_at = excluded.created_at, detected_type = excluded.detected_type",
            (ref.blob_hash, listing_md, listing.kind, EXTRACTOR_VERSION, now, listing.kind),
        )
        # 선택된 안 파일은 같은 실행에서 일반 해시 처리를 받는다.
        skipped = self._skipped_hashes()
        for mref, mdata in selected_payloads:
            if mref.blob_hash in skipped or self.skip.name_skipped(mref.filename):
                continue
            self._process_member_ref(mref, mdata)
        return True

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

    def _document(self, ref: BlobRef, data: bytes | None = None, *, allow_archive: bool = True) -> bool:
        row = self.conn.execute(
            "SELECT status, extractor_version FROM attachment_text WHERE blob_hash = ?", (ref.blob_hash,)
        ).fetchone()
        arc = (
            self.conn.execute(
                "SELECT opener_version FROM archive WHERE blob_hash = ?", (ref.blob_hash,)
            ).fetchone()
            if allow_archive
            else None
        )
        if row is not None and int(row["extractor_version"]) >= EXTRACTOR_VERSION:
            if not allow_archive:
                return False
            if str(row["status"]) != "unsupported" and (arc is None or int(arc[0]) >= ARCHIVE_OPENER_VERSION):
                return False
        content = data if data is not None else self.blobs.read(ref.blob_hash)
        detected = sniff(content, ref.filename)
        if allow_archive and detected in ARCHIVE_KINDS:
            return self._archive(ref, content, detected)
        if row is not None and int(row["extractor_version"]) >= EXTRACTOR_VERSION:
            return False
        if detected == "image":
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

    refs_union = (
        "SELECT blob_hash FROM body_image WHERE mail_id=m.id UNION"
        " SELECT blob_hash FROM attachment WHERE mail_id=m.id AND is_inline=0 AND blob_hash IS NOT NULL UNION"
        " SELECT am.member_hash FROM attachment a JOIN archive_member am ON am.archive_hash=a.blob_hash"
        " WHERE a.mail_id=m.id AND a.is_inline=0 AND am.status='ok' AND am.member_hash IS NOT NULL"
    )
    if skip_set:
        return (
            "EXISTS (SELECT 1 FROM (" + refs_union + ")"  # noqa: S608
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
            f" AND a.blob_hash IS NOT NULL AND NOT (a.filename IS NOT NULL AND ({name_checks})) UNION"
            " SELECT am.member_hash FROM attachment a JOIN archive_member am ON am.archive_hash=a.blob_hash"
            " WHERE a.mail_id=m.id AND a.is_inline=0 AND am.status='ok' AND am.member_hash IS NOT NULL) refs"
            " WHERE NOT EXISTS (SELECT 1 FROM image i WHERE i.blob_hash=refs.blob_hash)"
            " AND NOT EXISTS (SELECT 1 FROM attachment_text t WHERE t.blob_hash=refs.blob_hash"
            " AND t.extractor_version>=?)) AND (" + receipt + ")",
            (*like_args, EXTRACTOR_VERSION, *args),
        )
    return (
        "EXISTS (SELECT 1 FROM (" + refs_union + ") refs"  # noqa: S608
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
        self._archive_upgrade_done = False
        self._archive_upgrade_ids: list[int] | None = None
        self._archive_backfill_needed = False
        self._reopened_done = False

    def finish(self) -> None:
        self._extractor = None
        self._skipped = None
        self._rule = None
        self._upgrade_done = False
        self._archive_upgrade_done = False
        self._archive_upgrade_ids = None
        self._archive_backfill_needed = False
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

    def _archive_upgrades(self, conn: sqlite3.Connection, cursor: Any | None) -> list[int]:
        """opener_version이 낮거나 기존 unsupported 중 압축 형식인 첨부를 가진 메일."""
        if self._archive_upgrade_ids is None:
            _, skipped = self._snapshot_skip(conn)
            mids: set[int] = set()
            for row in conn.execute(
                "SELECT DISTINCT a.mail_id, a.blob_hash FROM attachment a"
                " JOIN archive ar ON ar.blob_hash = a.blob_hash"
                " WHERE a.is_inline = 0 AND ar.opener_version < ?",
                (ARCHIVE_OPENER_VERSION,),
            ):
                if str(row["blob_hash"]) not in skipped:
                    mids.add(int(row["mail_id"]))
            saved_row = conn.execute(
                "SELECT value FROM setting WHERE key = ?", (ARCHIVE_BACKFILL_SETTING,)
            ).fetchone()
            saved_ver = int(json.loads(saved_row[0])) if saved_row else 0
            if saved_ver < ARCHIVE_OPENER_VERSION:
                self._archive_backfill_needed = True
                checked: dict[str, bool] = {}
                for row in conn.execute(
                    "SELECT a.mail_id, a.blob_hash, a.filename FROM attachment a"
                    " JOIN attachment_text t ON t.blob_hash = a.blob_hash"
                    " WHERE a.is_inline = 0 AND t.status = 'unsupported'"
                    " AND NOT EXISTS (SELECT 1 FROM archive ar WHERE ar.blob_hash = a.blob_hash)"
                ):
                    digest = str(row["blob_hash"])
                    if digest in skipped:
                        continue
                    is_arc = checked.get(digest)
                    if is_arc is None:
                        try:
                            path = self.blobs.path_for(digest)
                            with path.open("rb") as fp:
                                sample = fp.read(65536)
                            is_arc = sniff(sample, row["filename"]) in ARCHIVE_KINDS
                        except OSError:
                            is_arc = False
                        checked[digest] = is_arc
                    if is_arc:
                        mids.add(int(row["mail_id"]))
            self._archive_upgrade_ids = sorted(mids)
        after = int((cursor or {}).get("archive_upgrade", 0)) if isinstance(cursor, dict) else 0
        return [mid for mid in self._archive_upgrade_ids if mid > after][: self.batch_size]

    def prepare_batch(self, ctx: BatchContext, cursor: Any | None) -> None:
        """이번 묶음 메일의 문서를 쓰기 트랜잭션 밖에서 미리 추출한다. 고르는 규칙은 run_batch와 같다."""
        extractor = self._handler(ctx.conn)
        extractor.ready.clear()
        extractor.ready_archives.clear()
        pending = self._pending(ctx.conn)
        if "mail_ids" in ctx.params and not ctx.params.get("retry_failed"):
            targets = unfinished_ids(ctx.conn, pending, ctx.params["mail_ids"], self.batch_size)
        elif ctx.params.get("retry_failed"):
            refs = ctx.failed_items("attachments.extract", str(cursor or ""), self.batch_size)
            targets = [int(ref.split(":")[1]) for ref in refs]
        else:
            targets = [] if self._upgrade_done else [int(row[0]) for row in self._upgrades(ctx.conn, cursor)]
            if not targets and not self._archive_upgrade_done:
                targets = self._archive_upgrades(ctx.conn, cursor)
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
                self._extractor.ready_archives.clear()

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
        arc_old = [] if self._archive_upgrade_done else self._archive_upgrades(ctx.conn, cursor)
        if arc_old:
            for mid in arc_old:
                ctx.isolate(EXTRACT, f"mail:{mid}", partial(self._handler(ctx.conn).process_mail, mid))
            last_mid = arc_old[-1]
            rem = sum(1 for m in (self._archive_upgrade_ids or []) if m > last_mid)
            return BatchResult(
                {"archive_upgrade": last_mid},
                len(arc_old),
                False,
                remaining=rem + pending_count(ctx.conn, SUBSCRIBER, {MAIL_TRIAGED}),
            )
        if self._archive_backfill_needed:
            ctx.conn.execute(
                "INSERT INTO setting VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (ARCHIVE_BACKFILL_SETTING, json.dumps(ARCHIVE_OPENER_VERSION)),
            )
            self._archive_backfill_needed = False
        self._archive_upgrade_done = True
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
