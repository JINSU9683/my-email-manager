"""메일 원천의 짧은 사용자 조작. 원천·사본의 쓰기는 수집 모듈이 맡는다."""

from __future__ import annotations

import sqlite3

from mailmgr.core.events import COPY_CHANGED, publish


def unregister_source(conn: sqlite3.Connection, source_id: int) -> None:
    if conn.execute("SELECT 1 FROM source WHERE id=?", (source_id,)).fetchone() is None:
        raise LookupError("가져올 곳을 찾을 수 없습니다")
    conn.execute("UPDATE source SET status='unregistered' WHERE id=?", (source_id,))
    conn.execute("UPDATE folder SET watched=0 WHERE source_id=?", (source_id,))
    conn.execute("UPDATE mail_copy SET status='source_unregistered' WHERE source_id=?", (source_id,))
    for row in conn.execute("SELECT DISTINCT mail_id FROM mail_copy WHERE source_id=?", (source_id,)):
        publish(conn, COPY_CHANGED, {"mail_id": row[0], "source_id": source_id})
