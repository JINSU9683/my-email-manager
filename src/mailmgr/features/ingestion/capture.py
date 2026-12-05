"""원본 확보: 원천에서 받은 메일을 원본층(raw_object, mail, mail_copy, recipient, attachment)에 넣는다.

메일 식별·사본 통합·변화 판단은 수집 설계 문서 "변화 판단"과 데이터 모델 문서 "메일 식별"을 따른다.

- 원본 파일을 DB 행보다 먼저 보관소에 쓴다(트랜잭션이 실패하면 가리키는 행 없는 파일만 남는다).
- 한 메일의 처리는 호출한 쪽이 연 트랜잭션(작업 실행기의 묶음) 안에서 끝난다.
"""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum

from mailmgr.core.events import COPY_CHANGED, MAIL_CAPTURED, publish
from mailmgr.core.store import BlobStore, now_utc
from mailmgr.features.ingestion.domain.props import (
    ATTACH_BY_VALUE,
    ATTACH_EMBEDDED_MSG,
    ATTACH_OLE,
    MSGFLAG_READ,
    PR_ATTACH_CONTENT_ID,
    PR_ATTACH_FILENAME,
    PR_ATTACH_LONG_FILENAME,
    PR_ATTACH_METHOD,
    PR_ATTACH_MIME_TAG,
    PR_ATTACHMENT_HIDDEN,
    PR_BODY,
    PR_CLIENT_SUBMIT_TIME,
    PR_CONVERSATION_INDEX,
    PR_CONVERSATION_TOPIC,
    PR_FLAG_STATUS,
    PR_HTML,
    PR_IN_REPLY_TO,
    PR_INTERNET_MESSAGE_ID,
    PR_INTERNET_REFERENCES,
    PR_LAST_MODIFICATION_TIME,
    PR_MESSAGE_CLASS,
    PR_MESSAGE_DELIVERY_TIME,
    PR_MESSAGE_FLAGS,
    PR_RTF_COMPRESSED,
    PR_SEARCH_KEY,
    AttachmentBag,
    MessageBag,
    attachment_int,
    attachment_text,
    iso_utc,
)
from mailmgr.features.ingestion.merge import next_mail_id

# Message-ID가 같아도 보낸 사람·보낸 시각(이 초 이내)이 같아야 같은 메일로 본다.
MESSAGE_ID_TIME_WINDOW_S = 60


class Outcome(StrEnum):
    NEW = "new"  # 새 메일
    NEW_COPY = "new_copy"  # 이미 아는 메일의 새 사본(다른 원천·폴더)
    MOVED = "moved"  # 같은 원천 안에서 위치만 바뀜
    CHANGED = "changed"  # 같은 사본, 수정 시각이 바뀜
    UNCHANGED = "unchanged"
    SKIPPED = "skipped"  # 완전 삭제한 메일


@dataclass(frozen=True)
class CopyRef:
    """원천의 싼 목록 한 줄."""

    copy_key: str
    search_key: str | None
    message_id: str | None
    last_modified: str | None
    nid: int | None = None
    entry_id: str | None = None
    received_at: str | None = None
    categories: str | None = None


@dataclass(frozen=True)
class Captured:
    """`fetch` 결과: 원본 파일 바이트와 그것을 읽은 속성 묶음, 첨부 바이트."""

    format: str  # msg | pst_props
    bag: MessageBag
    attachment_data: dict[int, bytes]
    raw_bytes: bytes | None = None  # msg 파일 바이트. pst_props는 속성 묶음을 직렬화해 만든다


def copy_ref_from_bag(bag: MessageBag, copy_key: str, *, nid: int | None = None) -> CopyRef:
    sk = bag.raw(PR_SEARCH_KEY)
    return CopyRef(
        copy_key=copy_key,
        search_key=sk.hex() if sk else None,
        message_id=_clean_id(bag.text(PR_INTERNET_MESSAGE_ID)),
        last_modified=iso_utc(bag.time(PR_LAST_MODIFICATION_TIME)),
        nid=nid,
        received_at=iso_utc(bag.time(PR_MESSAGE_DELIVERY_TIME)),
        # pypff의 name_to_id_map_entry는 이름 조회 API를 노출하지 않는다.
        # Keywords를 임의의 0x8000 이상 속성 ID로 추측하지 않고 PST 범주는 비워 둔다.
    )


@dataclass(frozen=True)
class Scan:
    """수집 한 번의 문맥."""

    id: int  # 작업 번호. 사본의 last_seen_scan에 남는다
    source_id: int
    full: bool  # 전체 목록을 훑는가(이동·사라짐 판단은 전체 목록에서만 한다)


class Capturer:
    def __init__(self, conn: sqlite3.Connection, blobs: BlobStore) -> None:
        self.conn = conn
        self.blobs = blobs

    # --- 원천·폴더 ---------------------------------------------------------------------------
    def folder_id(self, source_id: int, folder_key: str, path: str) -> int:
        return upsert_folder(self.conn, source_id, folder_key, path)

    # --- 메일 한 통 ---------------------------------------------------------------------------
    def capture(
        self, scan: Scan, folder_id: int, ref: CopyRef, fetch: Callable[[], Captured]
    ) -> tuple[Outcome, int | None]:
        """목록 한 줄을 처리한다. 필요할 때만 `fetch`를 부른다. (결과, 메일 번호)를 돌려준다."""
        if self._tombstoned(ref):
            return Outcome.SKIPPED, None
        now = now_utc()
        copy = self.conn.execute(
            "SELECT * FROM mail_copy WHERE source_id = ? AND copy_key = ?", (scan.source_id, ref.copy_key)
        ).fetchone()

        if copy is not None:
            moved_folder = copy["folder_id"] != folder_id
            was_removed = copy["status"] != "present"
            self.conn.execute(
                "UPDATE mail_copy SET folder_id = ?, status = 'present', last_seen_at = ?, last_seen_scan = ?"
                ", categories = ? WHERE id = ?",
                (folder_id, now, scan.id, ref.categories, copy["id"]),
            )
            if ref.last_modified is not None and ref.last_modified != copy["last_modified_utc"]:
                self._refresh_copy(copy, ref, fetch())
                return Outcome.CHANGED, int(copy["mail_id"])
            if moved_folder or was_removed or copy["categories"] != ref.categories:
                publish(self.conn, COPY_CHANGED, {"mail_id": copy["mail_id"], "copy_id": copy["id"]})
                outcome = Outcome.MOVED if moved_folder or was_removed else Outcome.CHANGED
                return outcome, int(copy["mail_id"])
            return Outcome.UNCHANGED, int(copy["mail_id"])

        # 처음 보는 사본 키
        captured: Captured | None = None
        found = self._find_by_ref(ref)
        if found is None:
            captured = fetch()
            found = self._find_by_bag(captured.bag)
        if found is None:
            if captured is None:
                raise RuntimeError("새 메일인데 원본을 받지 않았다")
            mail_id, raw_id = self._insert_mail(captured, embedded_in=None)
            self._insert_copy(scan, folder_id, ref, mail_id, raw_id, "new", captured.bag)
            publish(self.conn, MAIL_CAPTURED, {"mail_id": mail_id})
            return Outcome.NEW, mail_id

        mail_id, basis = found
        if scan.full and basis == "search_key":
            # 같은 원천에서 이번 훑기에 아직 보지 못한 같은 메일의 사본이 있으면 이동으로 본다(PoC-2).
            stale = self.conn.execute(
                "SELECT id FROM mail_copy WHERE mail_id = ? AND source_id = ?"
                " AND (last_seen_scan IS NULL OR last_seen_scan != ?) ORDER BY id LIMIT 1",
                (mail_id, scan.source_id, scan.id),
            ).fetchone()
            if stale is not None:
                self.conn.execute(
                    "UPDATE mail_copy SET copy_key = ?, nid = ?, entry_id = ?, folder_id = ?, status = "
                    "'present',"
                    " last_modified_utc = ?, last_seen_at = ?, last_seen_scan = ?, categories = ?"
                    " WHERE id = ?",
                    (
                        ref.copy_key,
                        ref.nid,
                        ref.entry_id,
                        folder_id,
                        ref.last_modified,
                        now,
                        scan.id,
                        ref.categories,
                        stale["id"],
                    ),
                )
                publish(self.conn, COPY_CHANGED, {"mail_id": mail_id, "copy_id": stale["id"]})
                return Outcome.MOVED, mail_id
        raw_id = self._store_raw(captured) if captured is not None else None
        self._insert_copy(scan, folder_id, ref, mail_id, raw_id, basis, captured.bag if captured else None)
        publish(self.conn, COPY_CHANGED, {"mail_id": mail_id})
        return Outcome.NEW_COPY, mail_id

    def finish_scan(
        self,
        scan: Scan,
        folder_ids: list[int],
        oldest_received: dict[int, str | None] | None = None,
    ) -> int:
        """이동 판단 뒤 보지 못한 사본의 상태만 바꾼다. Outlook의 빈 폴더는 모두 기간 밖이다.

        COM은 저장하지 않은 목록 항목까지 포함한 폴더별 경계를 넘긴다. 직접 수집 호출은 이번에
        본 사본의 받은 시각으로 경계를 구한다. PST 원천에는 오프라인 기간 구분을 적용하지 않는다.
        """
        if not scan.full or not folder_ids:
            return 0
        marks = ",".join("?" * len(folder_ids))
        source = self.conn.execute("SELECT kind FROM source WHERE id = ?", (scan.source_id,)).fetchone()
        outlook = source is not None and source["kind"] == "outlook"
        if outlook and oldest_received is None:
            oldest_received = {
                r["folder_id"]: r["oldest"]
                for r in self.conn.execute(
                    "SELECT c.folder_id, MIN(COALESCE(m.received_at, m.sent_at)) AS oldest FROM mail_copy c"
                    " JOIN mail m ON m.id = c.mail_id WHERE c.source_id = ? AND c.last_seen_scan = ?"
                    " GROUP BY c.folder_id",
                    (scan.source_id, scan.id),
                )
            }
        rows = self.conn.execute(
            "SELECT c.id, c.mail_id, c.folder_id, c.status, COALESCE(m.received_at, m.sent_at) AS received_at"  # noqa: S608
            " FROM mail_copy c"
            " JOIN mail m ON m.id = c.mail_id"
            f" WHERE c.source_id = ? AND c.folder_id IN ({marks})"
            " AND c.status != 'source_unregistered' AND (c.last_seen_scan IS NULL OR c.last_seen_scan != ?)",
            (scan.source_id, *folder_ids, scan.id),
        ).fetchall()
        changed = 0
        for r in rows:
            status = "removed_from_mailbox"
            if outlook:
                oldest = (oldest_received or {}).get(r["folder_id"])
                if oldest is None or (r["received_at"] is not None and r["received_at"] < oldest):
                    status = "outside_offline_window"
            if status == r["status"]:
                continue
            self.conn.execute("UPDATE mail_copy SET status = ? WHERE id = ?", (status, r["id"]))
            publish(self.conn, COPY_CHANGED, {"mail_id": r["mail_id"], "copy_id": r["id"]})
            changed += 1
        return changed

    def known_copy(self, source_id: int, copy_key: str) -> bool:
        """이 원천에 이미 있는 사본인가. 가져오기 시작일 밖이어도 아는 사본은 평소처럼 본다."""
        return (
            self.conn.execute(
                "SELECT 1 FROM mail_copy WHERE source_id = ? AND copy_key = ?", (source_id, copy_key)
            ).fetchone()
            is not None
        )

    # --- 내부 ---------------------------------------------------------------------------------
    def _tombstoned(self, ref: CopyRef) -> bool:
        if ref.search_key is None and ref.message_id is None:
            return False
        row = self.conn.execute(
            "SELECT 1 FROM purge_tombstone WHERE search_key = ? OR internet_message_id = ? LIMIT 1",
            (ref.search_key, ref.message_id),
        ).fetchone()
        return row is not None

    def _find_by_ref(self, ref: CopyRef) -> tuple[int, str] | None:
        if ref.search_key:
            row = self.conn.execute(
                "SELECT id FROM mail WHERE search_key = ? AND is_restored = 0 ORDER BY id LIMIT 1",
                (ref.search_key,),
            ).fetchone()
            if row is not None:
                return int(row["id"]), "search_key"
        return None

    def _find_by_bag(self, bag: MessageBag) -> tuple[int, str] | None:
        """SearchKey가 없거나 달라도 Message-ID + 보낸 사람·시각, 그다음 대체 키로 같은 메일을 찾는다."""
        message_id = _clean_id(bag.text(PR_INTERNET_MESSAGE_ID))
        _, sender = bag.sender()
        sent = iso_utc(bag.time(PR_CLIENT_SUBMIT_TIME))
        if message_id:
            row = self.conn.execute(
                "SELECT id FROM mail WHERE internet_message_id = ? AND is_restored = 0"
                " AND COALESCE(lower(sender_address), '') = COALESCE(lower(?), '')"
                " AND (sent_at IS NULL OR ? IS NULL OR abs(julianday(sent_at) - julianday(?)) * 86400 <= ?)"
                " ORDER BY id LIMIT 1",
                (message_id, sender, sent, sent, MESSAGE_ID_TIME_WINDOW_S),
            ).fetchone()
            if row is not None:
                return int(row["id"]), "message_id"
        key = fallback_key(bag)
        row = self.conn.execute(
            "SELECT id FROM mail WHERE fallback_key = ? AND is_restored = 0 ORDER BY id LIMIT 1", (key,)
        ).fetchone()
        return (int(row["id"]), "fallback") if row is not None else None

    def _store_raw(self, captured: Captured) -> int:
        for i, att in enumerate(captured.bag.attachments):
            data = captured.attachment_data.get(i)
            if data is not None:
                att.blob_hash = self.blobs.put(data)
        raw = captured.raw_bytes if captured.raw_bytes is not None else captured.bag.to_bytes()
        digest = self.blobs.put(raw)
        row = self.conn.execute("SELECT id FROM raw_object WHERE blob_hash = ?", (digest,)).fetchone()
        if row is not None:
            return int(row["id"])
        cur = self.conn.execute(
            "INSERT INTO raw_object (blob_hash, format, size, captured_at) VALUES (?, ?, ?, ?)",
            (digest, captured.format, len(raw), now_utc()),
        )
        return _rowid(cur)

    def _insert_mail(self, captured: Captured, embedded_in: int | None) -> tuple[int, int | None]:
        raw_id = self._store_raw(captured) if embedded_in is None else None
        mail_id = self._insert_mail_row(captured.bag, raw_id, embedded_in)
        self._insert_children(mail_id, captured.bag)
        return mail_id, raw_id

    def _insert_mail_row(self, bag: MessageBag, raw_id: int | None, embedded_in: int | None) -> int:
        sk = bag.raw(PR_SEARCH_KEY)
        ci = bag.raw(PR_CONVERSATION_INDEX)
        cur = self.conn.execute(
            "INSERT INTO mail (id, search_key, internet_message_id, fallback_key, canonical_raw_id, subject,"
            " sender_name, sender_address, sent_at, received_at, conversation_index, conversation_topic,"
            " in_reply_to, references_header, message_class, embedded_in_attachment_id, created_at)"
            " VALUES (:id, :search_key, :internet_message_id, :fallback_key, :canonical_raw_id, :subject,"
            " :sender_name, :sender_address, :sent_at, :received_at, :conversation_index,"
            " :conversation_topic,"
            " :in_reply_to, :references_header, :message_class, :embedded_in_attachment_id, :created_at)",
            {
                **mail_text_fields(bag),
                "id": next_mail_id(self.conn),
                "search_key": sk.hex() if sk else None,
                "fallback_key": fallback_key(bag),
                "canonical_raw_id": raw_id,
                "sent_at": iso_utc(bag.time(PR_CLIENT_SUBMIT_TIME)),
                "received_at": iso_utc(bag.time(PR_MESSAGE_DELIVERY_TIME)),
                "conversation_index": ci.hex() if ci else None,
                "embedded_in_attachment_id": embedded_in,
                "created_at": now_utc(),
            },
        )
        return _rowid(cur)

    def _insert_children(self, mail_id: int, bag: MessageBag) -> None:
        for seq, (kind, name, addr) in enumerate(bag.recipient_list()):
            self.conn.execute(
                "INSERT INTO recipient (mail_id, seq, kind, name, address) VALUES (?, ?, ?, ?, ?)",
                (mail_id, seq, kind, name, addr),
            )
        codec = bag.string8_codec
        for ordinal, att in enumerate(bag.attachments):
            method_no = attachment_int(att, PR_ATTACH_METHOD) or ATTACH_BY_VALUE
            method = {ATTACH_EMBEDDED_MSG: "embedded_msg", ATTACH_OLE: "ole"}.get(method_no, "file")
            cur = self.conn.execute(
                "INSERT INTO attachment (mail_id, ordinal, filename, mime, content_id, size, blob_hash, "
                "method,"
                " is_inline) VALUES (:mail_id, :ordinal, :filename, :mime, :content_id, :size, :blob_hash,"
                " :method, :is_inline)",
                {
                    **attachment_text_fields(att, codec),
                    "mail_id": mail_id,
                    "ordinal": ordinal,
                    "size": att.size,
                    "blob_hash": att.blob_hash,
                    "method": method,
                    "is_inline": int(bool(attachment_int(att, PR_ATTACHMENT_HIDDEN))),
                },
            )
            if att.embedded is not None:
                # 첨부 안의 메일도 메일 행이 된다(사본 없음, 부모 첨부를 가리킨다).
                child = self._insert_mail_row(att.embedded, None, _rowid(cur))
                self._insert_children(child, att.embedded)
                publish(self.conn, MAIL_CAPTURED, {"mail_id": child})

    def _insert_copy(
        self,
        scan: Scan,
        folder_id: int,
        ref: CopyRef,
        mail_id: int,
        raw_id: int | None,
        basis: str,
        bag: MessageBag | None,
    ) -> None:
        now = now_utc()
        read, flag = _light(bag)
        self.conn.execute(
            "INSERT INTO mail_copy (mail_id, source_id, folder_id, copy_key, nid, entry_id, raw_id, "
            "match_basis,"
            " last_modified_utc, first_seen_at, last_seen_at, last_seen_scan, read, flag_status, categories)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                mail_id,
                scan.source_id,
                folder_id,
                ref.copy_key,
                ref.nid,
                ref.entry_id,
                raw_id,
                basis,
                ref.last_modified,
                now,
                now,
                scan.id,
                read,
                flag,
                ref.categories,
            ),
        )

    def _refresh_copy(self, copy: sqlite3.Row, ref: CopyRef, captured: Captured) -> None:
        """수정된 사본: 가벼운 속성(읽음·플래그)을 고치고, 원본이 바뀌었으면 새 원본 개체를 기록한다."""
        raw_id = self._store_raw(captured)
        read, flag = _light(captured.bag)
        self.conn.execute(
            "UPDATE mail_copy SET last_modified_utc = ?, raw_id = ?, read = ?, flag_status = ? WHERE id = ?",
            (ref.last_modified, raw_id, read, flag, copy["id"]),
        )
        publish(self.conn, COPY_CHANGED, {"mail_id": copy["mail_id"], "copy_id": copy["id"]})
        mail = self.conn.execute(
            "SELECT canonical_raw_id FROM mail WHERE id = ?", (copy["mail_id"],)
        ).fetchone()
        if mail is not None and mail["canonical_raw_id"] != raw_id and _body_changed(self, mail, captured):
            self.conn.execute("UPDATE mail SET canonical_raw_id = ? WHERE id = ?", (raw_id, copy["mail_id"]))
            publish(self.conn, MAIL_CAPTURED, {"mail_id": copy["mail_id"]})


def mail_text_fields(bag: MessageBag) -> dict[str, str | None]:
    sender_name, sender_address = bag.sender()
    return {
        "subject": bag.subject(),
        "sender_name": sender_name,
        "sender_address": sender_address,
        "conversation_topic": bag.text(PR_CONVERSATION_TOPIC),
        "internet_message_id": _clean_id(bag.text(PR_INTERNET_MESSAGE_ID)),
        "in_reply_to": _clean_id(bag.text(PR_IN_REPLY_TO)),
        "references_header": bag.text(PR_INTERNET_REFERENCES),
        "message_class": bag.text(PR_MESSAGE_CLASS),
    }


def attachment_text_fields(att: AttachmentBag, codec: str | None) -> dict[str, str | None]:
    return {
        "filename": attachment_text(att, PR_ATTACH_LONG_FILENAME, codec)
        or attachment_text(att, PR_ATTACH_FILENAME, codec),
        "mime": attachment_text(att, PR_ATTACH_MIME_TAG, codec),
        "content_id": attachment_text(att, PR_ATTACH_CONTENT_ID, codec),
    }


def upsert_folder(conn: sqlite3.Connection, source_id: int, folder_key: str, path: str) -> int:
    """원천 안의 폴더 행. 같은 키면 경로만 고친다(폴더 이름 변경)."""
    row = conn.execute(
        "SELECT id, path FROM folder WHERE source_id = ? AND folder_key = ?", (source_id, folder_key)
    ).fetchone()
    if row is not None:
        if row["path"] != path:
            conn.execute("UPDATE folder SET path = ? WHERE id = ?", (path, row["id"]))
        return int(row["id"])
    cur = conn.execute(
        "INSERT INTO folder (source_id, path, folder_key) VALUES (?, ?, ?)", (source_id, path, folder_key)
    )
    return _rowid(cur)


def _body_changed(cap: Capturer, mail: sqlite3.Row, captured: Captured) -> bool:
    """본문(HTML·RTF·텍스트) 바이트가 바뀌었는가. 읽음 표시 같은 변경으로 정규화를 다시 돌리지 않는다."""
    if mail["canonical_raw_id"] is None:
        return True
    row = cap.conn.execute(
        "SELECT blob_hash, format FROM raw_object WHERE id = ?", (mail["canonical_raw_id"],)
    ).fetchone()
    if row is None or row["format"] != captured.format or captured.format != "pst_props":
        return False  # .msg는 저장할 때마다 바이트가 달라질 수 있어 본문 비교를 정규화에 맡긴다
    old = MessageBag.from_bytes(cap.blobs.read(row["blob_hash"]))
    return body_digest(old) != body_digest(captured.bag)


def body_digest(bag: MessageBag) -> str:
    h = hashlib.sha256()
    for tag in (PR_HTML, PR_RTF_COMPRESSED, PR_BODY):
        h.update(bag.raw(tag) or b"")
        h.update(b"\x00")
    return h.hexdigest()


def fallback_key(bag: MessageBag) -> str:
    """SearchKey·Message-ID가 없을 때 쓰는 대체 키: 보낸 사람·보낸 시각·제목·본문 해시."""
    _, sender = bag.sender()
    parts = [
        (sender or "").lower(),
        iso_utc(bag.time(PR_CLIENT_SUBMIT_TIME)) or "",
        bag.subject() or "",
        body_digest(bag),
    ]
    return hashlib.sha256("\x1f".join(parts).encode()).hexdigest()


def _light(bag: MessageBag | None) -> tuple[int | None, int | None]:
    if bag is None:
        return None, None
    flags = bag.integer(PR_MESSAGE_FLAGS)
    return (None if flags is None else int(bool(flags & MSGFLAG_READ))), bag.integer(PR_FLAG_STATUS)


def _clean_id(value: str | None) -> str | None:
    if not value:
        return None
    return value.strip() or None


def _rowid(cur: sqlite3.Cursor) -> int:
    if cur.lastrowid is None:
        raise RuntimeError("행 번호를 받지 못했다")
    return cur.lastrowid
