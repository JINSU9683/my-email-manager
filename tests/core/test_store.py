from __future__ import annotations

import hashlib
import logging
import sqlite3
import threading
import time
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


def _busy_loader(tmp_path: Path, stop: threading.Event, batches: list[int], hold: float) -> None:
    """적재 스레드 흉내: 짧은 쓰기 트랜잭션을 쉬지 않고 이어 연다."""
    s = Store(tmp_path, background=True)
    try:
        while not stop.is_set():
            with s.batch() as conn:
                conn.execute("INSERT INTO t VALUES (1)")
                time.sleep(hold)
            batches.append(1)
    finally:
        s.close()


@pytest.mark.timing
def test_request_write_is_not_starved_by_back_to_back_background_batches(
    store: Store, tmp_path: Path
) -> None:
    store.writer.execute("CREATE TABLE t (x INTEGER)")
    stop, batches = threading.Event(), []
    loader = threading.Thread(target=_busy_loader, args=(tmp_path, stop, batches, 0.03))
    loader.start()
    try:
        while len(batches) < 5:
            time.sleep(0.01)
        for _ in range(5):
            started = time.perf_counter()
            request = Store(tmp_path)
            try:
                with request.batch() as conn:
                    conn.execute("INSERT INTO t VALUES (2)")
            finally:
                request.close()
            assert time.perf_counter() - started < 0.5
        # 요청 쪽 쓰기가 끝나면 적재는 이어 간다.
        before = len(batches)
        while len(batches) < before + 3:
            time.sleep(0.01)
    finally:
        stop.set()
        loader.join()
    assert store.writer.execute("SELECT COUNT(*) FROM t WHERE x=2").fetchone()[0] == 5


def test_background_waits_for_request_write_then_continues(store: Store, tmp_path: Path) -> None:
    store.writer.execute("CREATE TABLE t (x INTEGER)")
    order: list[str] = []
    inside = threading.Event()
    release = threading.Event()

    def request() -> None:
        own = Store(tmp_path)
        with own.batch() as conn:
            inside.set()
            release.wait(5)
            conn.execute("INSERT INTO t VALUES (2)")
            order.append("request")
        own.close()

    def loader() -> None:
        own = Store(tmp_path, background=True)
        with own.batch() as conn:
            conn.execute("INSERT INTO t VALUES (1)")
            order.append("loader")
        own.close()

    first = threading.Thread(target=request)
    first.start()
    assert inside.wait(5)
    second = threading.Thread(target=loader)
    second.start()
    time.sleep(0.2)
    # 요청 쪽 트랜잭션이 열려 있는 동안 적재는 기다린다.
    assert order == [] and second.is_alive()
    release.set()
    first.join()
    second.join()
    assert order == ["request", "loader"]


@pytest.mark.timing
def test_request_write_gives_up_like_sqlite_when_background_holds_too_long(
    store: Store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mailmgr.core.store import db

    monkeypatch.setattr(db, "WRITE_WAIT_S", 0.2)
    background = Store(tmp_path, background=True)
    with background.batch():
        started = time.perf_counter()
        with pytest.raises(sqlite3.OperationalError, match="locked"), store.batch():
            pass
        assert time.perf_counter() - started < 1
    background.close()
    # 포기한 뒤 대기자 표시가 남지 않아 적재가 막히지 않는다.
    with background.batch() as conn:
        conn.execute("SELECT 1")


def _write_events(caplog: pytest.LogCaptureFixture, event: str) -> list[logging.LogRecord]:
    return [r for r in caplog.records if getattr(r, "safe_event", None) == event]


def test_long_background_write_is_logged_with_its_label(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from mailmgr.core.store import db

    monkeypatch.setattr(db, "SLOW_WRITE_S", 0.0)
    background = Store(tmp_path, background=True)
    caplog.set_level(logging.WARNING, logger="mailmgr.core.store.db")
    with db.write_label("ingestion.normalize"), background.batch() as conn:
        conn.execute("CREATE TABLE t (x INTEGER)")
    with background.batch() as conn:
        conn.execute("INSERT INTO t VALUES (1)")
    background.close()
    records = _write_events(caplog, "slow_write")
    assert [(r.category, r.detail) for r in records] == [  # type: ignore[attr-defined]
        ("ingestion.normalize", "commit"),
        ("test_store:test_long_background_write_is_logged_with_its_label", "commit"),
    ]
    assert all(r.seconds >= 0 for r in records)  # type: ignore[attr-defined]


def test_short_writes_and_request_writes_are_not_logged_as_slow(
    store: Store, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="mailmgr.core.store.db")
    background = Store(tmp_path, background=True)
    with background.batch() as conn:
        conn.execute("CREATE TABLE t (x INTEGER)")
    background.close()
    with store.batch() as conn:
        conn.execute("INSERT INTO t VALUES (1)")
    assert not _write_events(caplog, "slow_write")
    assert not _write_events(caplog, "write_wait")


@pytest.mark.timing
def test_request_write_timeout_is_logged_with_caller(
    store: Store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from mailmgr.core.store import db

    monkeypatch.setattr(db, "WRITE_WAIT_S", 0.2)
    caplog.set_level(logging.WARNING, logger="mailmgr.core.store.db")
    background = Store(tmp_path, background=True)
    with background.batch(), pytest.raises(sqlite3.OperationalError, match="locked"), store.batch():
        pass
    background.close()
    (record,) = _write_events(caplog, "write_wait")
    assert record.category == "test_store:test_request_write_timeout_is_logged_with_caller"  # type: ignore[attr-defined]
    assert record.detail == "timeout"  # type: ignore[attr-defined]
    assert record.waited_seconds >= 0.2  # type: ignore[attr-defined]
