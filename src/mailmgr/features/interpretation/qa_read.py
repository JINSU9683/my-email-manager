"""질문 기능 조립에 제공하는 완료된 메일·파일 해석."""

import sqlite3


def summary(conn: sqlite3.Connection, mid: int) -> str | None:
    row = conn.execute(
        "SELECT summary FROM mail_interpretation WHERE mail_id=? AND status='done'", (mid,)
    ).fetchone()
    return str(row[0]) if row else None


def file_interpretation(conn: sqlite3.Connection, digest: str, *, image: bool) -> tuple[str, str]:
    """완료된 (설명, 본문 글자). 설명과 원문을 구분해 포트에서 조립한다."""
    if image:
        row = conn.execute(
            "SELECT description,text_md FROM image_text WHERE blob_hash=? AND status='done'", (digest,)
        ).fetchone()
        summary_row = conn.execute(
            "SELECT summary FROM image_summary WHERE blob_hash=? AND status='done'", (digest,)
        ).fetchone()
        description = "\n".join(
            str(r) for r in (summary_row[0] if summary_row else "", row[0] if row else "") if r
        )
        return description, str(row[1]) if row else ""
    row = conn.execute(
        "SELECT description,scan_text FROM attachment_interpretation WHERE blob_hash=? AND status='done'",
        (digest,),
    ).fetchone()
    scan = conn.execute(
        "SELECT scan_text FROM scan_reading WHERE blob_hash=? AND status='done'", (digest,)
    ).fetchone()
    return str(row[0]) if row else "", str(scan[0]) if scan else str(row[1]) if row else ""


def blobs_with_interpretation(conn: sqlite3.Connection, pattern: str) -> set[str]:
    """완료된 이미지 해석·이미지 요약·첨부 설명·스캔 글이 공백을 지운 채 LIKE 무늬(ESCAPE '!')에
    맞는 파일 해시."""

    def like(column: str) -> str:
        return (
            f"REPLACE(REPLACE(REPLACE(REPLACE({column},' ',''),char(10),''),char(13),''),char(9),'')"
            " LIKE :p ESCAPE '!'"
        )

    rows = conn.execute(
        "SELECT blob_hash FROM image_text WHERE status='done'"  # noqa: S608 - 고정 열 식
        f" AND ({like('text_md')} OR {like('description')})"
        f" UNION SELECT blob_hash FROM image_summary WHERE status='done' AND {like('summary')}"
        " UNION SELECT blob_hash FROM attachment_interpretation WHERE status='done'"
        f" AND ({like('description')} OR {like('scan_text')})"
        f" UNION SELECT blob_hash FROM scan_reading WHERE status='done' AND {like('scan_text')}",
        {"p": pattern},
    )
    return {str(r[0]) for r in rows}
