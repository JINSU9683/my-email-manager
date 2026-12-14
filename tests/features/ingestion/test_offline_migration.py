"""기존 사본의 데이터와 제약을 보존하며 오프라인 상태를 더한다."""

import sqlite3
from pathlib import Path

import pytest

from mailmgr.core.store import CORE_MIGRATIONS, Store
from mailmgr.features.ingestion.schema import INGESTION_MIGRATIONS


def test_existing_copies_survive_offline_status_migration(tmp_path: Path) -> None:
    store = Store(tmp_path)
    try:
        store.migrate([*CORE_MIGRATIONS, *INGESTION_MIGRATIONS[:3]])
        conn = store.writer
        conn.execute("INSERT INTO source(id,kind) VALUES(1,'outlook')")
        conn.execute("INSERT INTO folder(id,source_id,path,folder_key) VALUES(1,1,'받은 편지함','inbox')")
        conn.execute("INSERT INTO raw_object VALUES(1,'hash','msg',42,'2026-01-01')")
        conn.execute("INSERT INTO mail(id,canonical_raw_id,created_at) VALUES(1,1,'2026-01-01')")
        for i, status in enumerate(("present", "removed_from_mailbox", "source_unregistered"), 1):
            conn.execute(
                "INSERT INTO mail_copy VALUES(?,1,1,1,?,?,?,1,'search_key','2026-02-01',?,"
                "'2026-01-01','2026-02-01',123,1,2,'범주')",
                (i, f"key{i}", i, f"entry{i}", status),
            )
        before = [tuple(row) for row in conn.execute("SELECT * FROM mail_copy ORDER BY id")]
        foreign_keys = [tuple(row) for row in conn.execute("PRAGMA foreign_key_list(mail_copy)")]
        assert store.migrate(INGESTION_MIGRATIONS) == [
            ("ingestion", 4),
            ("ingestion", 5),
            ("ingestion", 6),
            ("ingestion", 7),
            ("ingestion", 8),
            ("ingestion", 9),
            ("ingestion", 10),
            ("ingestion", 11),
            ("ingestion", 12),
        ]
        assert [tuple(row) for row in conn.execute("SELECT * FROM mail_copy ORDER BY id")] == before
        assert [tuple(row) for row in conn.execute("PRAGMA foreign_key_list(mail_copy)")] == foreign_keys
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert any(row["name"] == "mail_copy_mail" for row in conn.execute("PRAGMA index_list(mail_copy)"))
        assert any(
            row["name"] == "mail_copy_folder_mail" for row in conn.execute("PRAGMA index_list(mail_copy)")
        )
        assert any(row["name"] == "mail_mailbox_recent" for row in conn.execute("PRAGMA index_list(mail)"))
        conn.execute("UPDATE mail_copy SET status='outside_offline_window' WHERE id=1")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE mail_copy SET status='invalid' WHERE id=1")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE mail_copy SET mail_id=999 WHERE id=1")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE mail_copy SET copy_key='key2' WHERE id=1")
        assert store.migrate(INGESTION_MIGRATIONS) == []
    finally:
        store.close()
