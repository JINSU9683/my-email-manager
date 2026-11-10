"""메일함에 필요한 완료 요약과 해석 대기 여부."""

import sqlite3

from mailmgr.features.interpretation.service import mail_input


def mailbox_summary(
    conn: sqlite3.Connection, mid: int, state: str, restored: bool
) -> tuple[str | None, bool]:
    row = conn.execute(
        "SELECT summary,status,input_hash FROM mail_interpretation WHERE mail_id=?", (mid,)
    ).fetchone()
    value = mail_input(conn, mid, state) if row and row["status"] == "done" and not restored else None
    done = bool(
        row and row["status"] == "done" and (restored or (value and value.input_hash == row["input_hash"]))
    )
    return (str(row["summary"])[:100] if row and row["status"] == "done" else None, not restored and not done)
