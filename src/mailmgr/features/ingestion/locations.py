"""메일의 Outlook 위치(사본의 원천·폴더·상태). 뷰어와 인용 진단이 함께 쓴다."""

from __future__ import annotations

import sqlite3


def mail_locations(conn: sqlite3.Connection, mail_id: int) -> list[dict[str, str | None]]:
    return [
        dict(row)
        for row in conn.execute(
            "SELECT s.display_name AS source,f.path AS folder,c.status"
            " FROM mail_copy c JOIN source s ON s.id=c.source_id"
            " LEFT JOIN folder f ON f.id=c.folder_id WHERE c.mail_id=? ORDER BY c.id",
            (mail_id,),
        )
    ]
