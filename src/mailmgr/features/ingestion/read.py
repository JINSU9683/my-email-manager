"""원본과 정규화층을 읽는 MailReadPort 구현. 조회 중 DB·보관소에 쓰지 않는다."""

from __future__ import annotations

import hashlib
import json
import mimetypes
import re
import sqlite3
from collections.abc import Callable
from contextlib import suppress
from email import policy
from email.parser import BytesParser
from email.utils import getaddresses, parseaddr, parsedate_to_datetime

from mailmgr.core.ports import MailAttachment, MailBody, MailFile, MailImage, MailView
from mailmgr.core.store import BlobStore
from mailmgr.features.ingestion.adapters.msg_file import parse_msg
from mailmgr.features.ingestion.body import extract_body
from mailmgr.features.ingestion.domain.props import (
    PR_ATTACH_CONTENT_ID,
    PR_ATTACH_LONG_FILENAME,
    PR_ATTACH_MIME_TAG,
    PR_CLIENT_SUBMIT_TIME,
    PR_INTERNET_CPID,
    PR_MESSAGE_DELIVERY_TIME,
    MessageBag,
    attachment_text,
    iso_utc,
)
from mailmgr.features.ingestion.locations import mail_locations
from mailmgr.features.ingestion.merge import representative_mail
from mailmgr.features.ingestion.normalize import Normalizer


def file_mime(data: bytes, suggested: str = "application/octet-stream") -> str:
    """원본의 선언만 믿어 HTML·SVG를 실행 가능한 미리보기로 내주지 않는다."""
    for signature, mime in (
        (b"\x89PNG\r\n\x1a\n", "image/png"),
        (b"\xff\xd8\xff", "image/jpeg"),
        (b"GIF87a", "image/gif"),
        (b"GIF89a", "image/gif"),
        (b"%PDF-", "application/pdf"),
        (b"BM", "image/bmp"),
        (b"II*\x00", "image/tiff"),
        (b"MM\x00*", "image/tiff"),
    ):
        if data.startswith(signature):
            return mime
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    if data[4:12] in {b"ftypavif", b"ftypavis"}:
        return "image/avif"
    if re.match(rb"\s*(?:<\?xml[^>]*\?>\s*)?<svg(?:\s|>)", data[:4096], re.I):
        return "image/svg+xml"
    if suggested.startswith("image/") or suggested == "application/pdf":
        return "application/octet-stream"
    return (
        suggested
        if suggested and "\n" not in suggested and "\r" not in suggested
        else "application/octet-stream"
    )


class MailReader:
    def __init__(
        self,
        conn: sqlite3.Connection,
        blobs: BlobStore,
        state: Callable[[sqlite3.Connection, int], str | None] = lambda conn, mid: None,
    ) -> None:
        self.conn, self.blobs, self.state = conn, blobs, state

    def _bag(self, row: sqlite3.Row) -> MessageBag:
        return Normalizer(self.conn, self.blobs).load_bag(row)

    def _body(self, row: sqlite3.Row) -> MailBody:
        if row["is_restored"]:
            return MailBody("markdown", row["new_body_md"] or "")
        bag = self._bag(row)
        body = extract_body(bag)
        images = []
        for a in self.conn.execute("SELECT * FROM attachment WHERE mail_id=?", (row["id"],)):
            if not a["blob_hash"]:
                continue
            original = bag.attachments[a["ordinal"]] if a["ordinal"] < len(bag.attachments) else None
            location = attachment_text(original, 0x3713, bag.string8_codec) if original else None
            images.append(MailImage(a["blob_hash"], a["content_id"], location))
        images.extend(
            MailImage(hashlib.sha256(pict).hexdigest(), pict_index=i, size=len(pict), mime=file_mime(pict))
            for i, pict in enumerate(body.picts)
        )
        return MailBody(
            body.source,
            body.html if body.html is not None else body.rtf or body.text or "",
            body.charset or (str(bag.integer(PR_INTERNET_CPID)) if bag.integer(PR_INTERNET_CPID) else None),
            tuple(images),
        )

    def read(self, mail_id: int) -> MailView | None:
        mail_id = representative_mail(self.conn, mail_id)
        row = self.conn.execute(
            "SELECT m.*,b.new_body_md FROM mail m LEFT JOIN mail_body b ON b.mail_id=m.id WHERE m.id=?",
            (mail_id,),
        ).fetchone()
        if row is None:
            return None
        body = self._body(row)
        inline_hashes = {
            r[0]
            for r in self.conn.execute(
                "SELECT blob_hash FROM body_image WHERE mail_id=? AND origin IN ('cid','rtf_pict')",
                (mail_id,),
            )
        }
        for image in body.images:
            if (
                image.content_id and "cid:" + image.content_id.strip("<>").lower() in body.content.lower()
            ) or (image.location and image.location in body.content):
                inline_hashes.add(image.blob_hash)
        copies = tuple(
            dict(r)
            for r in self.conn.execute(
                "SELECT s.display_name AS source,f.path AS folder,c.status,c.categories"
                " FROM mail_copy c JOIN source s ON s.id=c.source_id"
                " LEFT JOIN folder f ON f.id=c.folder_id WHERE c.mail_id=? ORDER BY c.id",
                (mail_id,),
            )
        )
        categories: set[str] = set()
        for c in copies:
            value = c["categories"] or ""
            try:
                parsed = json.loads(value)
            except (ValueError, TypeError):
                parsed = [p.strip() for p in value.split(",") if p.strip()]
            if not isinstance(parsed, list):
                parsed = [str(parsed)]
            categories.update(str(p) for p in parsed if isinstance(p, str))
        attachments = tuple(
            MailAttachment(
                a["id"],
                a["filename"] or "이름 없는 첨부",
                a["size"] or 0,
                a["mime"] or mimetypes.guess_type(a["filename"] or "")[0] or "application/octet-stream",
                a["blob_hash"],
                a["child"],
                a["method"] == "embedded_msg"
                or a["mime"] == "message/rfc822"
                or bool(a["child"])
                or (a["filename"] or "").lower().endswith((".eml", ".msg")),
                bool(a["is_inline"]) or a["blob_hash"] in inline_hashes,
            )
            for a in self.conn.execute(
                "SELECT a.*,m.id AS child FROM attachment a"
                " LEFT JOIN mail m ON m.embedded_in_attachment_id=a.id"
                " WHERE a.mail_id=? ORDER BY a.ordinal",
                (mail_id,),
            )
        )
        thread = tuple(
            dict(
                r,
                restored=bool(r["restored"]),
                has_attachments=bool(r["has_attachments"]),
                status=self.state(self.conn, r["id"]),
                normalized=bool(r["normalized"]),
            )
            for r in self.conn.execute(
                "SELECT m.id,m.subject,m.sender_name,m.sender_address,m.sent_at,t.depth,"
                "m.is_restored AS restored,"
                "b.body_source!='none' AND length(trim(b.new_body_md))>0 AS normalized,"
                "EXISTS(SELECT 1 FROM attachment a "
                "WHERE a.mail_id=m.id AND a.is_inline=0) AS has_attachments,"
                "substr(replace(b.new_body_md,char(10),' '),1,100) AS preview FROM thread_member t"
                " JOIN mail m ON m.id=t.mail_id LEFT JOIN mail_body b ON b.mail_id=m.id"
                " WHERE t.thread_id=(SELECT thread_id FROM thread_member WHERE mail_id=?)"
                " ORDER BY COALESCE(m.sent_at,m.received_at,m.created_at),m.id",
                (mail_id,),
            )
        )
        return MailView(
            mail_id,
            row["subject"] or "(제목 없음)",
            row["sender_name"],
            row["sender_address"],
            row["sent_at"],
            row["received_at"],
            bool(row["is_restored"]),
            body,
            tuple(
                dict(r)
                for r in self.conn.execute(
                    "SELECT kind,name,address FROM recipient WHERE mail_id=? ORDER BY seq", (mail_id,)
                )
            ),
            copies,
            tuple(sorted(categories)),
            attachments,
            thread,
            self.state(self.conn, mail_id),
            row["new_body_md"] or "",
            (row["sent_at"] or row["received_at"] or row["created_at"] or "")[:7],
            self._quoted_by(mail_id) if row["is_restored"] else (),
        )

    def _quoted_by(self, mail_id: int) -> tuple[dict[str, object], ...]:
        """복원 메일은 Outlook에 없으므로 그 인용을 담은 실제 메일과 위치를 출처로 돌려준다."""
        parents = self.conn.execute(
            "SELECT m.id,m.subject,m.sender_name,m.sender_address,m.sent_at FROM mail m"
            " WHERE m.is_restored=0 AND EXISTS(SELECT 1 FROM body_block b WHERE b.mail_id=m.id"
            " AND b.quoted_mail_id=?) ORDER BY COALESCE(m.sent_at,m.received_at,m.created_at),m.id",
            (mail_id,),
        ).fetchall()
        return tuple(
            dict(
                p,
                subject=p["subject"] or "(제목 없음)",
                copies=mail_locations(self.conn, p["id"]),
            )
            for p in parents
        )

    def file(self, mail_id: int, blob_hash: str, *, attachment_id: int | None = None) -> MailFile | None:
        mail_id = representative_mail(self.conn, mail_id)
        if attachment_id is not None:
            return self._attached_content(mail_id, attachment_id)[1].get(blob_hash)
        # 복원 메일에는 원본을 복제하지 않는다. 그 인용을 실제로 담은 메일만 파일 소유자로 인정한다.
        owners = [mail_id]
        owners.extend(
            r[0]
            for r in self.conn.execute(
                "SELECT DISTINCT b.mail_id FROM body_block b JOIN mail m ON m.id=b.mail_id"
                " WHERE b.quoted_mail_id=? AND m.is_restored=0"
                " AND EXISTS(SELECT 1 FROM mail WHERE id=? AND is_restored=1) ORDER BY b.mail_id",
                (mail_id, mail_id),
            )
        )
        for owner in owners:
            value = self._owned_file(owner, blob_hash)
            if value is not None:
                return value
        return None

    def _owned_file(self, mail_id: int, blob_hash: str) -> MailFile | None:
        a = self.conn.execute(
            "SELECT filename,mime FROM attachment WHERE mail_id=? AND blob_hash=?", (mail_id, blob_hash)
        ).fetchone()
        image = self.conn.execute(
            "SELECT 1 FROM body_image WHERE mail_id=? AND blob_hash=?", (mail_id, blob_hash)
        ).fetchone()
        if a or image:
            try:
                data = self.blobs.read(blob_hash)
            except FileNotFoundError:
                return None
            return MailFile(
                data,
                a["filename"] or "image" if a else "image",
                file_mime(data, a["mime"] or "application/octet-stream" if a else "application/octet-stream"),
            )
        # 아직 정규화되지 않은 원본의 RTF 그림도 읽기 요청에서 보관소에 쓰지 않고 돌려준다.
        row = self.conn.execute("SELECT * FROM mail WHERE id=? AND is_restored=0", (mail_id,)).fetchone()
        if row:
            for pict in extract_body(self._bag(row)).picts:
                if hashlib.sha256(pict).hexdigest() == blob_hash:
                    return MailFile(pict, "image", file_mime(pict))
        return None

    def attached(self, mail_id: int, attachment_id: int) -> MailView | None:
        return self._attached_content(mail_id, attachment_id)[0]

    def _attached_content(
        self, mail_id: int, attachment_id: int
    ) -> tuple[MailView | None, dict[str, MailFile]]:
        a = self.conn.execute(
            "SELECT * FROM attachment WHERE id=? AND mail_id=?", (attachment_id, mail_id)
        ).fetchone()
        if a is None:
            return None, {}
        child = self.conn.execute(
            "SELECT id FROM mail WHERE embedded_in_attachment_id=?", (attachment_id,)
        ).fetchone()
        if child:
            value = self.read(child["id"])
            files = {}
            if value:
                hashes = {i.blob_hash for i in value.body.images}
                hashes.update(a.blob_hash for a in value.attachments if a.blob_hash)
                for digest in hashes:
                    file = self.file(child["id"], digest)
                    if file:
                        files[digest] = file
            return value, files
        if not a["blob_hash"]:
            return None, {}
        raw = self.blobs.read(a["blob_hash"])
        if (a["filename"] or "").lower().endswith(".msg"):
            bag, payloads = parse_msg(raw)
            body = extract_body(bag)
            name, address = bag.sender()
            images, attachments = [], []
            files = {}
            for ordinal, payload in payloads.items():
                original = bag.attachments[ordinal]
                digest = hashlib.sha256(payload).hexdigest()
                filename = (
                    attachment_text(original, PR_ATTACH_LONG_FILENAME, bag.string8_codec) or "첨부 파일"
                )
                mime = file_mime(
                    payload, attachment_text(original, PR_ATTACH_MIME_TAG) or "application/octet-stream"
                )
                cid = attachment_text(original, PR_ATTACH_CONTENT_ID)
                location = attachment_text(original, 0x3713)
                files[digest] = MailFile(payload, filename, mime)
                images.append(MailImage(digest, cid, location))
                attachments.append(
                    MailAttachment(ordinal + 1, filename, len(payload), mime, digest, inline=bool(cid))
                )
            for i, pict in enumerate(body.picts):
                digest = hashlib.sha256(pict).hexdigest()
                images.append(MailImage(digest, pict_index=i, size=len(pict), mime=file_mime(pict)))
                files[digest] = MailFile(pict, "본문 그림", file_mime(pict))
            return MailView(
                mail_id,
                bag.subject() or "(제목 없음)",
                name,
                address,
                iso_utc(bag.time(PR_CLIENT_SUBMIT_TIME)),
                iso_utc(bag.time(PR_MESSAGE_DELIVERY_TIME)),
                False,
                MailBody(body.source, body.html or body.rtf or body.text or "", body.charset, tuple(images)),
                recipients=tuple(
                    {"kind": kind, "name": name, "address": address}
                    for kind, name, address in bag.recipient_list()
                ),
                attachments=tuple(attachments),
            ), files
        if not (a["filename"] or "").lower().endswith(".eml") and a["mime"] != "message/rfc822":
            return None, {}
        msg = BytesParser(policy=policy.default).parsebytes(raw)
        part = msg.get_body(preferencelist=("html", "plain"))
        if part is None:
            part = msg
        message_payload = part.get_payload(decode=True)
        content = message_payload if isinstance(message_payload, bytes) else b""
        # MessageBag과 동일한 문자셋 별칭·대체 규칙으로 읽는다.
        from mailmgr.features.ingestion.domain.props import codec_for_charset, decode_mail_text

        declared = part.get_content_charset()
        charset = codec_for_charset(declared) if declared else None
        sent = None
        if msg.get("Date"):
            with suppress(TypeError, ValueError):
                sent = iso_utc(parsedate_to_datetime(str(msg["Date"])))
        images, attachments = [], []
        files = {}
        for ordinal, item in enumerate(msg.walk()):
            if item.is_multipart() or item is part:
                continue
            item_payload = item.get_payload(decode=True)
            if not isinstance(item_payload, bytes):
                continue
            if (
                not item.get_filename()
                and not item.get("Content-ID")
                and item.get_content_disposition() != "attachment"
            ):
                continue
            digest = hashlib.sha256(item_payload).hexdigest()
            filename = item.get_filename() or "본문 이미지"
            mime = file_mime(item_payload, item.get_content_type())
            cid, location = item.get("Content-ID"), item.get("Content-Location")
            images.append(MailImage(digest, str(cid) if cid else None, str(location) if location else None))
            files[digest] = MailFile(item_payload, filename, mime)
            attachments.append(
                MailAttachment(ordinal + 1, filename, len(item_payload), mime, digest, inline=bool(cid))
            )
        name, address = parseaddr(str(msg.get("From", "")))
        recipients: tuple[dict[str, str | None], ...] = tuple(
            {"kind": kind, "name": name, "address": address}
            for kind, header in (("to", "To"), ("cc", "Cc"))
            for name, address in getaddresses([str(msg.get(header, ""))])
        )
        return MailView(
            mail_id,
            str(msg.get("Subject", "(제목 없음)")),
            name,
            address,
            sent,
            None,
            False,
            MailBody(
                "html" if part.get_content_type() == "text/html" else "plain",
                decode_mail_text(content, charset, replacement_codec="cp949"),
                charset,
                tuple(images),
            ),
            recipients=recipients,
            attachments=tuple(attachments),
        ), files
