"""질문 조립에 제공하는 원본층·정규화층의 읽기 함수."""

import re
import sqlite3
import unicodedata
from collections.abc import Callable

from mailmgr.features.ingestion.mailbox import mailbox_body


def mail_relation() -> str:
    return (
        "SELECT m.id,m.subject,m.sender_name,m.sender_address,m.sent_at,m.is_restored,"
        "COALESCE(m.received_at,m.sent_at) AS time,tm.thread_id,"
        "EXISTS(SELECT 1 FROM attachment a WHERE a.mail_id=m.id AND a.is_inline=0) AS has_attachments"
        " FROM mail m LEFT JOIN thread_member tm ON tm.mail_id=m.id"
    )


def body(conn: sqlite3.Connection, mid: int) -> str:
    text, signature = mailbox_body(conn, mid)
    signature = signature.strip()
    return (
        text.rstrip()[: -len(signature)].rstrip() if signature and text.rstrip().endswith(signature) else text
    )


def recipients(conn: sqlite3.Connection, mid: int) -> tuple[tuple[str, str | None, str | None], ...]:
    return tuple(
        (r[0], r[1], r[2])
        for r in conn.execute(
            "SELECT kind,name,address FROM recipient WHERE mail_id=? AND kind IN ('to','cc') ORDER BY seq,id",
            (mid,),
        )
    )


def attachment_matches(conn: sqlite3.Connection, name: str) -> dict[int, list[str]]:
    """{메일 번호: 맞은 첨부 이름}. 본문 이미지는 빼고, 이름이 맞은 첨부와 내용이 같은 첨부도 더한다."""
    key = "".join(unicodedata.normalize("NFC", name).casefold().split())
    if not key:
        return {}
    pattern = "%" + re.sub(r"([!%_])", r"!\1", key) + "%"
    rows = conn.execute(
        "WITH hit AS (SELECT blob_hash FROM attachment WHERE is_inline=0 AND blob_hash IS NOT NULL"
        " AND REPLACE(LOWER(filename),' ','') LIKE ? ESCAPE '!')"
        " SELECT mail_id,filename FROM attachment WHERE is_inline=0"
        " AND (REPLACE(LOWER(filename),' ','') LIKE ? ESCAPE '!' OR blob_hash IN (SELECT blob_hash FROM hit))"
        " ORDER BY mail_id,ordinal",
        (pattern, pattern),
    )
    result: dict[int, list[str]] = {}
    for mid, filename in rows:
        names = result.setdefault(int(mid), [])
        if filename and filename not in names:
            names.append(str(filename))
    return result


def attachments_named(conn: sqlite3.Connection, accept: Callable[[str], bool]) -> dict[int, list[str]]:
    """{메일 번호: 맞은 첨부 이름}. 이름 판정은 호출자가 준다(예: 이름 색인 키가 맞는가).

    attachment_matches와 같이 본문 이미지는 빼고 이름이 맞은 첨부와 내용이 같은 첨부도 더한다.
    """
    rows = conn.execute(
        "SELECT mail_id,filename,blob_hash FROM attachment WHERE is_inline=0 ORDER BY mail_id,ordinal"
    ).fetchall()
    hit = {row[2] for row in rows if row[1] and row[2] is not None and accept(str(row[1]))}
    result: dict[int, list[str]] = {}
    for mid, filename, digest in rows:
        named = bool(filename) and accept(str(filename))
        if not (named or (digest is not None and digest in hit)):
            continue
        names = result.setdefault(int(mid), [])
        if filename and filename not in names:
            names.append(str(filename))
    return result


def files(conn: sqlite3.Connection, mid: int) -> list[tuple[str, int | None, str | None, bool]]:
    """(해시, 첨부 번호, 이름, 이미지 여부). 장식 여부는 attachments에서 검사한다."""
    result: list[tuple[str, int | None, str | None, bool]] = []
    seen: set[str] = set()
    for row in conn.execute(
        "SELECT b.blob_hash,a.id,a.filename FROM body_image b LEFT JOIN attachment a"
        " ON a.id=(SELECT x.id FROM attachment x WHERE x.mail_id=b.mail_id AND x.blob_hash=b.blob_hash"
        " ORDER BY x.ordinal LIMIT 1) WHERE b.mail_id=? ORDER BY b.seq",
        (mid,),
    ):
        result.append((row[0], row[1], row[2], True))
        seen.add(row[0])
    for row in conn.execute(
        "SELECT blob_hash,id,filename,mime FROM attachment WHERE mail_id=? AND is_inline=0"
        " AND blob_hash IS NOT NULL ORDER BY ordinal",
        (mid,),
    ):
        if row[0] not in seen:
            result.append((row[0], row[1], row[2], (row[3] or "").startswith("image/")))
            seen.add(row[0])
    return result


def has_auto_marker(conn: sqlite3.Connection, mid: int) -> bool:
    return conn.execute("SELECT 1 FROM mail_marker WHERE mail_id=? LIMIT 1", (mid,)).fetchone() is not None


def replied_after(conn: sqlite3.Connection, mid: int, owners: tuple[str, ...]) -> bool:
    """같은 스레드의 더 늦은 발신을 확인한다. 복원된 인용도 스레드의 발신 증거다."""
    return any(
        (row[0] or "").lower() in owners
        for row in conn.execute(
            "SELECT later.sender_address FROM thread_member tm JOIN thread_member other"
            " ON other.thread_id=tm.thread_id JOIN mail original ON original.id=tm.mail_id"
            " JOIN mail later ON later.id=other.mail_id WHERE tm.mail_id=?"
            " AND COALESCE(later.sent_at,later.received_at)>COALESCE(original.sent_at,original.received_at)",
            (mid,),
        )
    )
