"""복원 메일 진단과 제목 보정. 원본·본문·복원 식별자는 바꾸지 않는다."""

from __future__ import annotations

import sqlite3
from dataclasses import asdict
from typing import Any

from mailmgr.core.events import MAIL_NORMALIZED, publish
from mailmgr.core.store import BlobStore
from mailmgr.features.ingestion.domain.quotes import parse_header, restored_subject
from mailmgr.features.ingestion.excerpt import quote_excerpt
from mailmgr.features.ingestion.locations import mail_locations
from mailmgr.features.ingestion.normalize import NORMALIZER_VERSION, Normalizer


def restored_details(conn: sqlite3.Connection, blobs: BlobStore, mail_id: int) -> dict[str, Any]:
    row = conn.execute("SELECT subject FROM mail WHERE id=? AND is_restored=1", (mail_id,)).fetchone()
    if row is None:
        raise ValueError("복원 메일을 찾을 수 없습니다")
    parents = []
    sources: dict[int, tuple[Any, list[Any]]] = {}
    for block in conn.execute(
        "SELECT b.*,m.subject AS parent_subject,m.sender_name AS parent_sender_name,"
        "m.sender_address AS parent_sender_address,m.sent_at AS parent_sent_at"
        " FROM body_block b JOIN mail m ON m.id=b.mail_id"
        " WHERE b.quoted_mail_id=? AND m.is_restored=0 ORDER BY b.mail_id,b.seq",
        (mail_id,),
    ):
        stored = parse_header(block["quote_header"] or "")
        item = inspect_quote(conn, blobs, block, sources)
        item.update(
            parent_id=block["mail_id"],
            parent_subject=block["parent_subject"],
            parent_sender_name=block["parent_sender_name"],
            parent_sender_address=block["parent_sender_address"],
            parent_sent_at=block["parent_sent_at"],
            parent_copies=mail_locations(conn, block["mail_id"]),
            stored_header=asdict(stored),
            subject=restored_subject(item["parsed_header"]["subject"], block["parent_subject"]),
        )
        parents.append(item)
    return {"mail_id": mail_id, "subject": row["subject"], "parents": parents}


def inspect_quote(
    conn: sqlite3.Connection,
    blobs: BlobStore,
    block: sqlite3.Row,
    sources: dict[int, tuple[Any, list[Any]]] | None = None,
) -> dict[str, Any]:
    """두 진단 경로가 공유하는 원본 재해석. 원문은 메모리 응답에만 둔다."""
    stored = parse_header(block["quote_header"] or "")
    item: dict[str, Any] = {
        "parsed_header": asdict(stored),
        "raw_quote_html": None,
        "raw_quote_text": None,
        "source_html": None,
        "source_excerpt": None,
    }
    sources = sources if sources is not None else {}
    try:
        pid = block["mail_id"]
        if pid not in sources:
            sources[pid] = Normalizer(conn, blobs).inspect_source(pid)
        body, segments = sources[pid]
        quotes = [s for s in segments if s.kind == "quote"]
        matches = [s for s in quotes if s.text == block["text_md"]]
        if len(matches) > 1 or not block["text_md"].strip():
            matches = [
                s for s in matches if stored.raw and s.header is not None and s.header.raw == stored.raw
            ]
        matched = matches[0] if len(matches) == 1 else None
        if matched is None:
            ordinal, count, version = conn.execute(
                "SELECT count(CASE WHEN seq<? THEN 1 END),count(*),"
                " (SELECT normalizer_version FROM mail_body WHERE mail_id=?)"
                " FROM body_block WHERE mail_id=? AND kind='quote'",
                (block["seq"], pid, pid),
            ).fetchone()
            if version == NORMALIZER_VERSION and ordinal < count == len(quotes):
                matched = quotes[ordinal]
        if matched is not None:
            item.update(
                parsed_header=asdict(matched.header or stored),
                raw_quote_html=matched.raw_html,
                raw_quote_text=matched.text,
                source_excerpt=quote_excerpt(body, segments, matched),
            )
        else:
            item["source_error"] = "QuoteNotFound"
        item["source_html"] = body.html
    except (OSError, ValueError, IndexError) as error:
        item["source_error"] = type(error).__name__
    return item


def repair_restored_subjects(conn: sqlite3.Connection, blobs: BlobStore) -> dict[str, int]:
    updated = []
    unavailable = 0
    skipped_unmatched = 0
    for row in conn.execute("SELECT id,subject FROM mail WHERE is_restored=1 ORDER BY id").fetchall():
        details = restored_details(conn, blobs, row["id"])
        parents = details["parents"]
        candidates = [
            p["subject"]
            for p in parents
            if p["subject"]
            and not p.get("source_error")
            and sum(c.isalnum() for c in (p["parsed_header"]["subject"] or "")) >= 2
        ]
        if not candidates:
            candidates = [p["subject"] for p in parents if p["subject"] and not p.get("source_error")]
        if not candidates:
            unavailable += 1
            if any(p.get("source_error") == "QuoteNotFound" for p in parents):
                skipped_unmatched += 1
                continue
            candidates = [p["subject"] for p in parents if p["subject"]]
        if candidates and candidates[0] != row["subject"]:
            conn.execute("UPDATE mail SET subject=? WHERE id=?", (candidates[0], row["id"]))
            publish(conn, MAIL_NORMALIZED, {"mail_id": row["id"]})
            updated.append(row["id"])
    Normalizer(conn, blobs).refresh_thread_titles(updated)
    return {
        "updated": len(updated),
        "source_unavailable": unavailable,
        "skipped_unmatched": skipped_unmatched,
    }
