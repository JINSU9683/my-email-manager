"""메일함에서 재사용하는 현재 상태와 내 수신 판정 읽기 경계."""

import sqlite3
from dataclasses import dataclass

from mailmgr.core.config import ConfigStore, default_config_store
from mailmgr.core.config.profile import load_profile
from mailmgr.features.triage.domain.rules import is_sent_folder
from mailmgr.features.triage.domain.user_rules import owner_recipient


@dataclass(frozen=True)
class OwnerIdentity:
    addresses: tuple[str, ...]
    names: tuple[str, ...]
    detected_addresses: tuple[str, ...]
    detected_names: tuple[str, ...]


def owner_identity(conn: sqlite3.Connection, config: ConfigStore | None = None) -> OwnerIdentity:
    """보낸 편지함에서 감지한 신원과 현재 프로필을 합친다."""
    detected = [
        row
        for row in conn.execute(
            "SELECT DISTINCT m.sender_address,m.sender_name,f.path FROM mail m"
            " JOIN mail_copy c ON c.mail_id=m.id JOIN folder f ON f.id=c.folder_id"
        )
        if is_sent_folder(row[2])
    ]
    addresses = tuple(sorted({str(row[0]).lower() for row in detected if row[0]}))
    names = tuple(sorted({str(row[1]) for row in detected if row[1]}))
    profile = load_profile(config or default_config_store())
    return OwnerIdentity(
        tuple(sorted(set(addresses) | set(profile.addresses))),
        tuple(sorted(set(names) | set(profile.names))),
        addresses,
        names,
    )


def mailbox_states() -> str:
    return "SELECT mail_id,state FROM mail_status WHERE state IN ('indexed','record_only')"


def owner_filter(
    conn: sqlite3.Connection, kind: str, config: ConfigStore | None = None
) -> tuple[str, list[str]]:
    owners = set(owner_identity(conn, config).addresses)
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
