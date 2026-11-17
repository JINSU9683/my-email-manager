"""질문에 쓰는 규칙 추출 텍스트와 장식 이미지의 읽기 경계."""

import sqlite3


def doc_versions(conn: sqlite3.Connection, digest: str) -> list[sqlite3.Row]:
    """해시가 속한 계보의 모든 판. 계보 밖의 파일은 빈 목록이다."""
    return list(
        conn.execute(
            "SELECT blob_hash,label,ordinal,first_mail_id,first_sent_at,is_latest FROM doc_version"
            " WHERE family_id=(SELECT family_id FROM doc_version WHERE blob_hash=?) ORDER BY ordinal",
            (digest,),
        )
    )


def image_info(conn: sqlite3.Connection, digest: str) -> tuple[bool, bool]:
    """(이미지 등록 여부, 장식 여부)."""
    row = conn.execute("SELECT is_decorative FROM image WHERE blob_hash=?", (digest,)).fetchone()
    return row is not None, bool(row[0]) if row else False


def extracted_text(conn: sqlite3.Connection, digest: str) -> str:
    row = conn.execute(
        "SELECT text_md FROM attachment_text WHERE blob_hash=? AND status='done'", (digest,)
    ).fetchone()
    return str(row[0]) if row else ""


def blobs_with_text(conn: sqlite3.Connection, pattern: str) -> set[str]:
    """공백을 지운 규칙 추출 텍스트가 LIKE 무늬(ESCAPE '!')에 맞는 파일 해시."""
    rows = conn.execute(
        "SELECT blob_hash FROM attachment_text WHERE status='done' AND REPLACE(REPLACE(REPLACE(REPLACE("
        "text_md,' ',''),char(10),''),char(13),''),char(9),'') LIKE ? ESCAPE '!'",
        (pattern,),
    )
    return {str(r[0]) for r in rows}
