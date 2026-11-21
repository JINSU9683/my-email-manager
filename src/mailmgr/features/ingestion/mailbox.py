"""메일함 조립에 제공하는 수집 소유 자료의 읽기 함수."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from typing import Any


def mailbox_relation() -> str:
    return (
        "SELECT m.id,m.subject,m.sender_name,m.sender_address,m.sent_at,m.is_restored,tm.thread_id,"
        "COALESCE(m.received_at,m.sent_at,'') AS time,"
        "EXISTS(SELECT 1 FROM attachment a WHERE a.mail_id=m.id AND a.is_inline=0) AS has_attachments"
        " FROM mail m JOIN mail_body b ON b.mail_id=m.id"
        " LEFT JOIN thread_member tm ON tm.mail_id=m.id"
        " WHERE b.body_source!='none' AND length(trim(b.new_body_md))>0"
    )


def mailbox_threads() -> str:
    return "SELECT id,COALESCE(NULLIF(title,''),'(제목 없음)') AS subject FROM thread"


def mailbox_filter(
    *,
    folders: tuple[int, ...],
    start: str | None,
    end: str | None,
    sender: str,
    participant: str,
    has_attachment: bool,
    q: str,
) -> tuple[str, list[Any]]:
    conditions = ["1"]
    args: list[Any] = []
    if folders:
        conditions.append(
            "EXISTS(SELECT 1 FROM mail_copy c WHERE c.mail_id=m.id AND c.folder_id IN ("  # noqa: S608
            + ",".join("?" for _ in folders)
            + "))"
        )
        args.extend(folders)
    if start:
        conditions.append("m.time>=?")
        args.append(start)
    if end:
        conditions.append("m.time<?")
        args.append(end)
    if sender:
        conditions.append(
            "(instr(lower(COALESCE(m.sender_name,'')),lower(?))>0 OR "
            "instr(lower(COALESCE(m.sender_address,'')),lower(?))>0)"
        )
        args.extend([sender, sender])
    if participant:
        conditions.append(
            "(instr(lower(COALESCE(m.sender_name,'')),lower(?))>0 OR "
            "instr(lower(COALESCE(m.sender_address,'')),lower(?))>0 OR EXISTS("
            "SELECT 1 FROM recipient r WHERE r.mail_id=m.id AND r.kind IN ('to','cc') AND "
            "(instr(lower(COALESCE(r.name,'')),lower(?))>0 OR "
            "instr(lower(COALESCE(r.address,'')),lower(?))>0)))"
        )
        args.extend([participant] * 4)
    if has_attachment:
        conditions.append("m.has_attachments=1")
    if q:
        conditions.append(
            "(instr(lower(COALESCE(m.subject,'')),lower(?))>0 OR "
            "instr(lower(COALESCE(m.sender_name,'')),lower(?))>0 OR "
            "instr(lower(COALESCE(m.sender_address,'')),lower(?))>0)"
        )
        args.extend([q] * 3)
    return " AND ".join(conditions), args


def mailbox_body(conn: sqlite3.Connection, mid: int) -> tuple[str, str]:
    row = conn.execute("SELECT new_body_md,signature_md FROM mail_body WHERE mail_id=?", (mid,)).fetchone()
    return (row[0], row[1]) if row else ("", "")


def mailbox_people(conn: sqlite3.Connection, mid: int) -> list[dict[str, str | None]]:
    return [
        dict(r)
        for r in conn.execute(
            "SELECT name,address FROM recipient WHERE mail_id=? AND kind IN ('to','cc') ORDER BY seq", (mid,)
        )
    ]


def mailbox_participants(
    conn: sqlite3.Connection, recent: sqlite3.Row, ordered: Iterable[sqlite3.Row] = ()
) -> list[dict[str, str | None]]:
    people: dict[str, dict[str, str | None]] = {}

    def person(name: str | None, address: str | None) -> None:
        key = (address or name or "").lower()
        if key and key not in people:
            people[key] = {"name": name, "address": address}

    person(recent["sender_name"], recent["sender_address"])
    for row in ordered:
        person(row["sender_name"], row["sender_address"])
        for recipient in mailbox_people(conn, row["id"]):
            person(recipient["name"], recipient["address"])
    return list(people.values())


def mailbox_facets(conn: sqlite3.Connection, target: str, prefix: str) -> dict[str, Any]:
    folders = [
        dict(r)
        for r in conn.execute(
            "WITH target AS (" + target + ") SELECT f.id,f.path,COUNT(DISTINCT m.id) AS mail_count"  # noqa: S608
            " FROM folder f LEFT JOIN mail_copy c ON c.folder_id=f.id"
            " LEFT JOIN target m ON m.id=c.mail_id WHERE f.watched=1 GROUP BY f.id ORDER BY f.path,f.id"
        )
    ]
    people = [
        dict(r)
        for r in conn.execute(
            "WITH target AS (" + target + "), people AS ("  # noqa: S608
            "SELECT sender_name AS name,sender_address AS address FROM target UNION "
            "SELECT r.name,r.address FROM recipient r JOIN target m ON m.id=r.mail_id"
            " WHERE r.kind IN ('to','cc'))"
            " SELECT name,address FROM people WHERE "
            "substr(lower(COALESCE(name,'')),1,length(?))=lower(?) OR "
            "substr(lower(COALESCE(address,'')),1,length(?))=lower(?) ORDER BY name,address LIMIT 20",
            (prefix, prefix, prefix, prefix),
        )
    ]
    return {"folders": folders, "people": people}
