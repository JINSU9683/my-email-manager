"""복원 메일 진단과 제목 보정. 원본·본문·복원 식별자는 바꾸지 않는다."""

from __future__ import annotations

import sqlite3
from dataclasses import asdict
from typing import Any

from mailmgr.core.events import MAIL_NORMALIZED, publish
from mailmgr.core.store import BlobStore
from mailmgr.features.ingestion.domain.quotes import parse_header, restored_subject
from mailmgr.features.ingestion.normalize import Normalizer


def restored_details(conn: sqlite3.Connection, blobs: BlobStore, mail_id: int) -> dict[str, Any]:
    row = conn.execute("SELECT subject FROM mail WHERE id=? AND is_restored=1", (mail_id,)).fetchone()
    if row is None:
        raise ValueError("복원 메일을 찾을 수 없습니다")
    parents = []
    normalizer = Normalizer(conn, blobs)
    sources: dict[int, tuple[Any, list[Any]]] = {}
    for block in conn.execute(
        "SELECT b.*,m.subject AS parent_subject FROM body_block b JOIN mail m ON m.id=b.mail_id"
        " WHERE b.quoted_mail_id=? AND m.is_restored=0 ORDER BY b.mail_id,b.seq",
        (mail_id,),
    ):
        stored = parse_header(block["quote_header"] or "")
        item: dict[str, Any] = {
            "parent_id": block["mail_id"],
            "stored_header": asdict(stored),
            "parsed_header": asdict(stored),
            "raw_quote_html": None,
            "subject": restored_subject(stored.subject, block["parent_subject"]),
        }
        try:
            pid = block["mail_id"]
            if pid not in sources:
                body, segments = normalizer.inspect_source(pid)
                sources[pid] = body, [s for s in segments if s.kind == "quote"]
            body, quotes = sources[pid]
            ordinal = conn.execute(
                "SELECT count(*) FROM body_block WHERE mail_id=? AND kind='quote' AND seq<?",
                (pid, block["seq"]),
            ).fetchone()[0]
            matched = next((s for s in quotes if s.text == block["text_md"]), None)
            if matched is None and ordinal < len(quotes):
                matched = quotes[ordinal]
            if matched is not None:
                header = matched.header or stored
                item.update(
                    parsed_header=asdict(header),
                    raw_quote_html=matched.raw_html,
                    raw_quote_text=matched.text,
                    subject=restored_subject(header.subject, block["parent_subject"]),
                )
            # 파서 전 원문도 함께 보여 주어 HTML 직렬화 과정의 변화까지 진단할 수 있게 한다.
            item["source_html"] = body.html
        except (OSError, ValueError, IndexError) as error:
            item["source_error"] = type(error).__name__
        parents.append(item)
    return {"mail_id": mail_id, "subject": row["subject"], "parents": parents}


def repair_restored_subjects(conn: sqlite3.Connection, blobs: BlobStore) -> dict[str, int]:
    updated = []
    unavailable = 0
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
            candidates = [p["subject"] for p in parents if p["subject"]]
            unavailable += 1
        if candidates and candidates[0] != row["subject"]:
            conn.execute("UPDATE mail SET subject=? WHERE id=?", (candidates[0], row["id"]))
            publish(conn, MAIL_NORMALIZED, {"mail_id": row["id"]})
            updated.append(row["id"])
    Normalizer(conn, blobs).refresh_thread_titles(updated)
    return {"updated": len(updated), "source_unavailable": unavailable}
