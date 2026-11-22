"""질문 조립에 제공하는 원본층·정규화층의 읽기 함수."""

import re
import sqlite3
import unicodedata
from collections.abc import Callable

from mailmgr.features.ingestion.mailbox import mailbox_body


def mail_relation() -> str:
    return (
        "SELECT m.id,m.subject,m.sender_name,m.sender_address,m.sent_at,m.created_at,m.is_restored,"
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


def like_pattern(text: str) -> str:
    """LIKE ... ESCAPE '!'에 쓰는 부분 일치 무늬."""
    return "%" + re.sub(r"([!%_])", r"!\1", text) + "%"


def thread_parents(conn: sqlite3.Connection, thread_id: int) -> dict[int, int | None]:
    """{메일 번호: 회신한 메일 번호}. 대상 여부는 호출자가 거른다."""
    return {
        int(r[0]): (int(r[1]) if r[1] is not None else None)
        for r in conn.execute(
            "SELECT mail_id,parent_mail_id FROM thread_member WHERE thread_id=?", (thread_id,)
        )
    }


def conversation_threads(conn: sqlite3.Connection, thread_id: int) -> list[int]:
    """같은 대화 키의 스레드와, 이 스레드에서 갈라졌거나 이 스레드가 갈라져 나온 스레드."""
    return [
        int(r[0])
        for r in conn.execute(
            "SELECT o.id FROM thread t JOIN thread o ON o.id!=t.id AND ("
            "(t.conversation_key IS NOT NULL AND o.conversation_key=t.conversation_key)"
            " OR o.derived_from_thread_id=t.id OR t.derived_from_thread_id=o.id) WHERE t.id=?",
            (thread_id,),
        )
    ]


def thread_attachment_blobs(conn: sqlite3.Connection, thread_id: int) -> list[str]:
    """스레드 메일의 첨부(본문 이미지 제외) 파일 해시."""
    return [
        str(r[0])
        for r in conn.execute(
            "SELECT DISTINCT a.blob_hash FROM attachment a JOIN thread_member tm ON tm.mail_id=a.mail_id"
            " WHERE tm.thread_id=? AND a.is_inline=0 AND a.blob_hash IS NOT NULL",
            (thread_id,),
        )
    ]


def threads_with_blob(conn: sqlite3.Connection, digest: str) -> list[int]:
    """그 파일을 첨부(본문 이미지 제외)로 주고받은 스레드."""
    return [
        int(r[0])
        for r in conn.execute(
            "SELECT DISTINCT tm.thread_id FROM attachment a JOIN thread_member tm ON tm.mail_id=a.mail_id"
            " WHERE a.blob_hash=? AND a.is_inline=0",
            (digest,),
        )
    ]


def without_spaces(column: str) -> str:
    """공백·줄바꿈·탭을 지운 열 식. 글자 찾기의 사전 거르기는 공백을 무시한다."""
    return f"REPLACE(REPLACE(REPLACE(REPLACE({column},' ',''),char(10),''),char(13),''),char(9),'')"


def mails_with_text(conn: sqlite3.Connection, pattern: str) -> set[int]:
    """공백을 지운 새 본문이나 첨부 이름(본문 이미지 제외)이 LIKE 무늬에 맞는 메일.

    LIKE는 ASCII 대소문자만 무시한다.
    """
    rows = conn.execute(
        "SELECT mail_id FROM mail_body WHERE "  # noqa: S608 - 고정 열 식
        + without_spaces("new_body_md")
        + " LIKE ? ESCAPE '!' UNION SELECT mail_id FROM attachment WHERE is_inline=0 AND "
        + without_spaces("filename")
        + " LIKE ? ESCAPE '!'",
        (pattern, pattern),
    )
    return {int(r[0]) for r in rows}


def mails_with_blob(conn: sqlite3.Connection, digest: str) -> set[int]:
    """그 파일이 첨부나 본문 이미지로 들어간 메일."""
    rows = conn.execute(
        "SELECT mail_id FROM attachment WHERE blob_hash=?"
        " UNION SELECT mail_id FROM body_image WHERE blob_hash=?",
        (digest, digest),
    )
    return {int(r[0]) for r in rows}


def attachment_names(conn: sqlite3.Connection, mid: int) -> list[tuple[int, str, str | None]]:
    """(첨부 번호, 이름, 해시). 본문 이미지와 이름 없는 첨부는 뺀다."""
    return [
        (int(r[0]), str(r[1]), r[2])
        for r in conn.execute(
            "SELECT id,filename,blob_hash FROM attachment WHERE mail_id=? AND is_inline=0"
            " AND filename IS NOT NULL AND filename!='' ORDER BY ordinal",
            (mid,),
        )
    ]


def attachment_hashes(conn: sqlite3.Connection, mid: int) -> list[tuple[str, str]]:
    """일반 첨부의 (해시, 이름). 이름 없는 재첨부도 같은 파일로 묶을 수 있다."""
    return [
        (str(r[0]), str(r[1] or ""))
        for r in conn.execute(
            "SELECT blob_hash,filename FROM attachment WHERE mail_id=? AND is_inline=0"
            " AND blob_hash IS NOT NULL ORDER BY ordinal",
            (mid,),
        )
    ]


def attachment_hashes_matching(conn: sqlite3.Connection, name: str) -> dict[str, str]:
    """부분 일치 단계에서 직접 맞은 해시와 이름. 재첨부의 별칭으로 다른 해시를 고르지 않는다."""
    key = "".join(unicodedata.normalize("NFC", name).casefold().split())
    if not key:
        return {}
    pattern = "%" + re.sub(r"([!%_])", r"!\1", key) + "%"
    return {
        str(r[0]): str(r[1])
        for r in conn.execute(
            "SELECT blob_hash,filename FROM attachment WHERE is_inline=0 AND blob_hash IS NOT NULL"
            " AND REPLACE(LOWER(filename),' ','') LIKE ? ESCAPE '!' ORDER BY mail_id,ordinal",
            (pattern,),
        )
    }
