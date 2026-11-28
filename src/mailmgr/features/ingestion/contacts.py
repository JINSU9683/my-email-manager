"""주소록 갱신(설계: design-docs/address-book-design.md 1절).

정규화가 메일 하나를 저장할 때 그 메일의 주소들과 보낸 사람 서명을 표에 맞춘다. LLM은 부르지 않는다.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable

from mailmgr.core.contacts import is_own_signature, signature_hash

NAMES_KEPT = 5


def _names(conn: sqlite3.Connection, address: str) -> list[str]:
    """그 주소로 나온 표시 이름, 자주 쓴 것 먼저."""
    rows = conn.execute(
        "SELECT name,COUNT(*) AS n FROM ("
        " SELECT sender_name AS name FROM mail WHERE lower(sender_address)=?"
        " UNION ALL SELECT name FROM recipient WHERE lower(address)=?"
        ") WHERE name IS NOT NULL AND trim(name)<>'' AND lower(trim(name))<>?"
        " GROUP BY trim(name) ORDER BY n DESC, name LIMIT ?",
        (address, address, address, NAMES_KEPT),
    ).fetchall()
    return [str(row[0]).strip() for row in rows]


def _upsert_contacts(conn: sqlite3.Connection, addresses: Iterable[str]) -> None:
    for address in dict.fromkeys(a.strip().lower() for a in addresses if a and a.strip()):
        conn.execute(
            "INSERT INTO contact(address,names) VALUES (?,?)"
            " ON CONFLICT(address) DO UPDATE SET names=excluded.names",
            (address, json.dumps(_names(conn, address), ensure_ascii=False)),
        )


def _upsert_signature(conn: sqlite3.Connection, mail_id: int) -> None:
    row = conn.execute(
        "SELECT m.sender_name,lower(m.sender_address),COALESCE(m.sent_at,m.received_at),b.signature_md"
        " FROM mail m JOIN mail_body b ON b.mail_id=m.id WHERE m.id=?",
        (mail_id,),
    ).fetchone()
    if row is None:
        return
    sender_name, address, at, signature = row[0], row[1], row[2], str(row[3] or "").strip()
    known = conn.execute("SELECT names FROM contact WHERE address=?", (address,)).fetchone()
    names = [str(sender_name or ""), *(json.loads(known[0]) if known else [])]
    own = bool(address and signature and is_own_signature(signature, names))
    digest = signature_hash(signature) if own else ""
    # 다시 정규화해 서명이 바뀌었거나 남의 서명으로 판정되면 이 메일이 남긴 이전 줄을 지운다.
    conn.execute("DELETE FROM contact_signature WHERE mail_id=? AND sig_hash<>?", (mail_id, digest))
    if not own:
        return
    conn.execute(
        "INSERT INTO contact_signature(address,sig_hash,signature,last_at,mail_id) VALUES (?,?,?,?,?)"
        " ON CONFLICT(address,sig_hash) DO UPDATE SET signature=excluded.signature,"
        " last_at=excluded.last_at, mail_id=excluded.mail_id"
        " WHERE COALESCE(excluded.last_at,'')>=COALESCE(contact_signature.last_at,'')",
        (address, digest, signature, at, mail_id),
    )


def _mail_addresses(conn: sqlite3.Connection, mail_id: int) -> list[str]:
    return [
        str(row[0])
        for row in conn.execute(
            "SELECT sender_address FROM mail WHERE id=? AND sender_address IS NOT NULL"
            " UNION ALL SELECT address FROM recipient"
            " WHERE mail_id=? AND kind IN ('to','cc') AND address IS NOT NULL",
            (mail_id, mail_id),
        )
    ]


def refresh_contacts(conn: sqlite3.Connection, mail_id: int) -> None:
    """메일 하나의 보낸 사람·받는 사람·참조 주소와 보낸 사람 서명을 주소록에 맞춘다."""
    _upsert_contacts(conn, _mail_addresses(conn, mail_id))
    _upsert_signature(conn, mail_id)


def backfill_contacts(conn: sqlite3.Connection) -> int:
    """주소록이 비어 있으면 정규화된 메일 전부로 채운다. 채운 주소 수(이미 있으면 0)."""
    if conn.execute("SELECT 1 FROM contact LIMIT 1").fetchone() is not None:
        return 0
    addresses = [
        str(row[0])
        for row in conn.execute(
            "SELECT m.sender_address FROM mail m JOIN mail_body b ON b.mail_id=m.id"
            " WHERE m.sender_address IS NOT NULL"
            " UNION SELECT r.address FROM recipient r JOIN mail_body b ON b.mail_id=r.mail_id"
            " WHERE r.kind IN ('to','cc') AND r.address IS NOT NULL"
        )
    ]
    _upsert_contacts(conn, addresses)
    for (mail_id,) in conn.execute(
        "SELECT mail_id FROM mail_body WHERE signature_md<>'' ORDER BY mail_id"
    ).fetchall():
        _upsert_signature(conn, int(mail_id))
    return int(conn.execute("SELECT COUNT(*) FROM contact").fetchone()[0])
