from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path

import pytest

from mailmgr.core.store import CORE_MIGRATIONS, Migration, Store, now_utc, savepoint


@pytest.fixture
def store(tmp_path: Path) -> Store:
    s = Store(tmp_path)
    s.migrate(CORE_MIGRATIONS)
    return s


def test_migrate_is_idempotent(tmp_path: Path) -> None:
    s = Store(tmp_path)
    assert s.migrate(CORE_MIGRATIONS) == [("core", 1), ("core", 2), ("core", 3)]
    assert s.migrate(CORE_MIGRATIONS) == []
    tables = {r["name"] for r in s.writer.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"job", "job_checkpoint", "job_failure", "event", "event_cursor", "purge_tombstone"} <= tables


def test_failed_migration_leaves_nothing(tmp_path: Path) -> None:
    s = Store(tmp_path)
    bad = Migration("t", 1, "CREATE TABLE a (x INTEGER);\nCREATE TABLE a (x INTEGER);")
    with pytest.raises(sqlite3.OperationalError):
        s.migrate([bad])
    tables = {r["name"] for r in s.writer.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "a" not in tables
    assert s.writer.execute("SELECT count(*) FROM schema_migration").fetchone()[0] == 0


def test_wal_and_foreign_keys(store: Store) -> None:
    assert store.writer.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert store.writer.execute("PRAGMA foreign_keys").fetchone()[0] == 1


def test_batch_rolls_back_on_error(store: Store) -> None:
    with pytest.raises(RuntimeError), store.batch() as conn:
        conn.execute("INSERT INTO job (kind, state, created_at) VALUES ('x', 'queued', ?)", (now_utc(),))
        raise RuntimeError
    assert store.writer.execute("SELECT count(*) FROM job").fetchone()[0] == 0


def test_savepoint_keeps_rest_of_batch(store: Store) -> None:
    with store.batch() as conn:
        conn.execute("INSERT INTO job (kind, state, created_at) VALUES ('a', 'queued', ?)", (now_utc(),))
        with pytest.raises(ValueError), savepoint(conn):
            conn.execute("INSERT INTO job (kind, state, created_at) VALUES ('b', 'queued', ?)", (now_utc(),))
            raise ValueError
    kinds = [r["kind"] for r in store.writer.execute("SELECT kind FROM job")]
    assert kinds == ["a"]


def test_reader_is_readonly(store: Store) -> None:
    reader = store.reader()
    with pytest.raises(sqlite3.OperationalError):
        reader.execute("INSERT INTO job (kind, state, created_at) VALUES ('a', 'queued', 'x')")


def test_now_utc_format() -> None:
    value = now_utc()
    assert value.endswith("Z") and len(value) == 20


def test_blob_store_dedupes_and_verifies(store: Store) -> None:
    data = "한글 첨부".encode()
    digest = store.blobs.put(data)
    assert digest == hashlib.sha256(data).hexdigest()
    assert store.blobs.put(data) == digest
    assert store.blobs.read(digest, verify=True) == data
    files = [p for p in store.blobs.root.rglob("*") if p.is_file()]
    assert len(files) == 1 and not files[0].name.startswith(".tmp-")


def test_blob_store_detects_tampering(store: Store) -> None:
    digest = store.blobs.put(b"original")
    store.blobs.path_for(digest).write_bytes(b"tampered")
    with pytest.raises(ValueError):
        store.blobs.read(digest, verify=True)


def test_blob_store_rejects_path_tricks(store: Store) -> None:
    with pytest.raises(ValueError):
        store.blobs.path_for("../../evil")
