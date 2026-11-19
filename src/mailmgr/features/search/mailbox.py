"""모델을 불러오지 않는 메일 색인 유효성 읽기."""

import sqlite3

from mailmgr.features.search.service import _file_names, _mail_raw_hash


class MailboxIndexReader:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        self.names: dict[str, str] | None = None

    def indexed(self, mid: int, state: str) -> bool:
        """메일함의 '색인 전' 표시가 필요한지 판단할 때 쓰는 완료 상태."""
        row = self.conn.execute(
            "SELECT m.is_restored,s.raw_input_hash,s.triage_state FROM mail m LEFT JOIN index_source s"
            " ON s.owner_kind='mail' AND s.owner_key=CAST(m.id AS TEXT) WHERE m.id=?",
            (mid,),
        ).fetchone()
        if row is None:
            return False
        if row["is_restored"]:
            return True  # 복원 메일에 별도 색인이 생길 때까지 기다리지 않는다.
        if row["triage_state"] != state:
            return False
        if self.names is None:
            self.names = _file_names(self.conn)
        raw = _mail_raw_hash(self.conn, mid, self.names)
        return bool(raw and raw[0] and row["raw_input_hash"] == raw[0])
