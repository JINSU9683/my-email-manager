"""저장된 머리글 기반 진단 목록. 원본은 상세 요청에서만 다시 읽는다."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import asdict
from typing import Any

from mailmgr.core.store import BlobStore
from mailmgr.features.ingestion.domain.quotes import missing_fields, parse_header
from mailmgr.features.ingestion.locations import mail_locations
from mailmgr.features.ingestion.restored import inspect_quote

FAILURES = (
    "SELECT b.*,m.subject,m.sender_name,m.sender_address,m.sent_at"
    " FROM body_block b JOIN mail m ON m.id=b.mail_id"
    " WHERE b.kind='quote' AND b.quoted_mail_id IS NULL AND m.is_restored=0"
)


def _item(row: sqlite3.Row) -> dict[str, Any]:
    header = parse_header(row["quote_header"] or "")
    return {
        **{
            key: row[key] for key in ("mail_id", "seq", "subject", "sender_name", "sender_address", "sent_at")
        },
        "missing": missing_fields(header),
        "header_raw": header.raw,
        "parsed": asdict(header),
        "preview": row["text_md"][:200],
    }


def _cursor(value: str | None, size: int) -> tuple[Any, ...] | None:
    if value is None:
        return None
    try:
        parts = json.loads(value)
        if (
            not isinstance(parts, list)
            or len(parts) != size
            or not isinstance(parts[0], str)
            or any(type(x) is not int for x in parts[1:])
        ):
            raise ValueError
        return tuple(parts)
    except (ValueError, TypeError) as error:
        raise ValueError("커서 형식을 확인하세요") from error


def quote_failures(
    conn: sqlite3.Connection, missing: str | None = None, cursor: str | None = None
) -> dict[str, Any]:
    after = _cursor(cursor, 3)
    counts = dict.fromkeys(("total", "sender", "sent", "to"), 0)
    items: list[dict[str, Any]] = []
    for row in conn.execute(FAILURES + " ORDER BY COALESCE(m.sent_at,'') DESC,m.id DESC,b.seq DESC"):
        item = _item(row)
        counts["total"] += 1
        for key in item["missing"]:
            counts[key] += 1
        key = (row["sent_at"] or "", row["mail_id"], row["seq"])
        if (
            (missing is None or missing in item["missing"])
            and (after is None or key < after)
            and len(items) < 51
        ):
            items.append(item)
    next_cursor = None
    if len(items) > 50:
        last = items[49]
        next_cursor = json.dumps([last["sent_at"] or "", last["mail_id"], last["seq"]])
    return {"items": items[:50], "counts": counts, "next_cursor": next_cursor}


def quote_failure_details(
    conn: sqlite3.Connection, blobs: BlobStore, mail_id: int, seq: int
) -> dict[str, Any]:
    row = conn.execute(FAILURES + " AND b.mail_id=? AND b.seq=?", (mail_id, seq)).fetchone()
    if row is None:
        raise LookupError("인용을 찾을 수 없습니다")
    return {**_item(row), **inspect_quote(conn, blobs, row), "parent_copies": mail_locations(conn, mail_id)}


def restored_list(conn: sqlite3.Connection, cursor: str | None = None) -> dict[str, Any]:
    after = _cursor(cursor, 2)
    rows = conn.execute(
        "SELECT m.id,m.subject,m.sender_name,m.sender_address,m.sent_at,"  # noqa: S608 - 고정 SQL과 바인딩
        " (SELECT count(DISTINCT b.mail_id) FROM body_block b WHERE b.quoted_mail_id=m.id) AS parent_count"
        " FROM mail m WHERE m.is_restored=1"
        + (" AND (COALESCE(m.sent_at,''),m.id)<(?,?)" if after else "")
        + " ORDER BY COALESCE(m.sent_at,'') DESC,m.id DESC LIMIT 51",
        after or (),
    ).fetchall()
    next_cursor = json.dumps([rows[49]["sent_at"] or "", rows[49]["id"]]) if len(rows) > 50 else None
    return {"items": [dict(row) for row in rows[:50]], "next_cursor": next_cursor}
