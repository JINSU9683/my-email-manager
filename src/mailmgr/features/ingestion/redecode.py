"""저장된 원본에서 이전 문자셋 판정 때문에 깨진 수집 속성을 보정한다."""

from __future__ import annotations

import sqlite3
import zlib
from dataclasses import dataclass, field, replace

from mailmgr.core.events import MAIL_CAPTURED, publish
from mailmgr.core.store import BlobStore
from mailmgr.features.ingestion.capture import attachment_text_fields, fallback_key, mail_text_fields
from mailmgr.features.ingestion.domain.props import (
    PR_BODY,
    PR_HTML,
    PT_STRING8,
    PT_UNICODE,
    Prop,
    decode_mail_text,
    is_western_codec,
)
from mailmgr.features.ingestion.normalize import Normalizer

TextFields = dict[str, str | None]


@dataclass
class RedecodeReport:
    rows: dict[str, int] = field(
        default_factory=lambda: dict.fromkeys(("mail", "recipient", "attachment"), 0)
    )
    fields: dict[str, int] = field(default_factory=dict)
    examples: list[dict[str, str | int | None]] = field(default_factory=list)
    unreadable: int = 0
    mail_ids: list[int] = field(default_factory=list)


def _legacy_props(props: dict[int, Prop], codec: str) -> dict[int, Prop]:
    # 비교할 이전 해석만 만든다. 본문 해시는 항상 저장된 원래 바이트를 사용한다.
    previous = props.copy()
    for tag, prop in props.items():
        if prop.ptype == PT_STRING8 and tag not in (PR_BODY, PR_HTML) and not prop.data.isascii():
            text = decode_mail_text(prop.data, codec, prefer_korean=False)
            previous[tag] = Prop(PT_UNICODE, text.encode("utf-16-le"))
    return previous


def _update(
    conn: sqlite3.Connection,
    table: str,
    row: sqlite3.Row,
    previous: TextFields,
    decoded: TextFields,
    report: RedecodeReport,
    dry_run: bool,
) -> bool:
    changes = {
        key: value for key, value in decoded.items() if row[key] == previous[key] and row[key] != value
    }
    if not changes:
        return False
    report.rows[table] += 1
    for key, value in changes.items():
        field_name = f"{table}.{key}"
        report.fields[field_name] = report.fields.get(field_name, 0) + 1
        if len(report.examples) < 8:
            report.examples.append(
                {"row_id": row["id"], "field": field_name, "before": row[key], "after": value}
            )
    if not dry_run:
        # 호출자가 정한 고정 표와 수집 속성 목록. 값은 전부 바인딩한다.
        assignments = ", ".join(f"{key}=?" for key in changes)
        conn.execute(f"UPDATE {table} SET {assignments} WHERE id=?", (*changes.values(), row["id"]))  # noqa: S608
    return True


def redecode(conn: sqlite3.Connection, blobs: BlobStore, *, dry_run: bool) -> RedecodeReport:
    report = RedecodeReport()
    source = Normalizer(conn, blobs)
    for row in conn.execute("SELECT * FROM mail WHERE is_restored=0 ORDER BY id"):
        mid = int(row["id"])
        try:
            bag = source.load_bag(row)
        except (OSError, ValueError, IndexError, KeyError, TypeError, EOFError, zlib.error):
            report.unreadable += 1
            continue
        codec = bag.string8_codec
        if not codec or not is_western_codec(codec):
            continue

        legacy = replace(
            bag,
            props=_legacy_props(bag.props, codec),
            recipients=[_legacy_props(props, codec) for props in bag.recipients],
        )
        previous, decoded = mail_text_fields(legacy), mail_text_fields(bag)
        if (previous["subject"], previous["sender_address"]) != (
            decoded["subject"],
            decoded["sender_address"],
        ):
            previous["fallback_key"], decoded["fallback_key"] = fallback_key(legacy), fallback_key(bag)
        changed = _update(conn, "mail", row, previous, decoded, report, dry_run)

        previous_people, people = legacy.recipient_list(), bag.recipient_list()
        for recipient in conn.execute("SELECT * FROM recipient WHERE mail_id=? ORDER BY seq,id", (mid,)):
            seq = recipient["seq"]
            if not 0 <= seq < len(people):
                continue
            kind, name, address = people[seq]
            _, old_name, old_address = previous_people[seq]
            if recipient["kind"] != kind or recipient["address"] not in (old_address, address):
                continue
            changed |= _update(
                conn,
                "recipient",
                recipient,
                {"name": old_name, "address": old_address},
                {"name": name, "address": address},
                report,
                dry_run,
            )

        for attachment in conn.execute("SELECT * FROM attachment WHERE mail_id=? ORDER BY ordinal", (mid,)):
            ordinal = attachment["ordinal"]
            if not 0 <= ordinal < len(bag.attachments):
                continue
            att = bag.attachments[ordinal]
            if att.blob_hash is not None and attachment["blob_hash"] != att.blob_hash:
                continue
            old_att = replace(att, props=_legacy_props(att.props, codec))
            previous, decoded = attachment_text_fields(old_att, codec), attachment_text_fields(att, codec)
            if any(attachment[key] not in (previous[key], decoded[key]) for key in decoded):
                continue
            changed |= _update(conn, "attachment", attachment, previous, decoded, report, dry_run)

        if changed:
            report.mail_ids.append(mid)
            if not dry_run:
                publish(conn, MAIL_CAPTURED, {"mail_id": mid})
    return report
