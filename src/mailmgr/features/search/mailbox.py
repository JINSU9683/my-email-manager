"""모델을 불러오지 않는 메일 색인 유효성 읽기."""

import sqlite3

from mailmgr.features.search.service import _file_names, _mail_raw_hash


class MailboxIndexReader:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        self.names: dict[str, str] | None = None

    def indexed(self, mid: int, state: str) -> bool:
        row = self.conn.execute(
            "SELECT raw_input_hash,triage_state FROM index_source WHERE owner_kind='mail' AND owner_key=?",
            (str(mid),),
        ).fetchone()
        if row is None or row["triage_state"] != state:
            return False
        if self.names is None:
            self.names = _file_names(self.conn)
        raw = _mail_raw_hash(self.conn, mid, self.names, "")
        return bool(raw and row["raw_input_hash"] == raw[0])
