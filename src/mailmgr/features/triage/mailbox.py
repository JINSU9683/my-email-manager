"""메일함에서 재사용하는 현재 상태와 내 수신 판정 읽기 경계."""

import sqlite3

from mailmgr.features.triage.domain.user_rules import owner_recipient
from mailmgr.features.triage.service import Triager


def mailbox_states() -> str:
    return "SELECT mail_id,state FROM mail_status WHERE state IN ('indexed','record_only')"


def owner_filter(conn: sqlite3.Connection, kind: str) -> tuple[str, list[str]]:
    owners = Triager(conn, None).owners()
    conn.create_function(
        "mailbox_owner_recipient",
        3,
        lambda actual, address, wanted: owner_recipient(actual, address, wanted, owners),
        deterministic=True,
    )
    return (
        "EXISTS(SELECT 1 FROM recipient r WHERE r.mail_id=m.id"
        " AND mailbox_owner_recipient(r.kind,r.address,?))",
        [kind],
    )
