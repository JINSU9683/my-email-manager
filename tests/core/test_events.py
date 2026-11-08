from __future__ import annotations

from pathlib import Path

import pytest

from mailmgr.core import events
from mailmgr.core.store import CORE_MIGRATIONS, Store


@pytest.fixture
def store(tmp_path: Path) -> Store:
    s = Store(tmp_path)
    s.migrate(CORE_MIGRATIONS)
    return s


def test_event_is_rolled_back_with_data(store: Store) -> None:
    with pytest.raises(RuntimeError), store.batch() as conn:
        events.publish(conn, events.MAIL_CAPTURED, {"mail_id": 1})
        raise RuntimeError
    assert store.writer.execute("SELECT count(*) FROM event").fetchone()[0] == 0


def test_unknown_event_type_rejected(store: Store) -> None:
    with pytest.raises(ValueError), store.batch() as conn:
        events.publish(conn, "mail.unknown", {})


def test_subscriber_sees_only_its_types_but_cursor_moves_past_others(store: Store) -> None:
    with store.batch() as conn:
        events.publish(conn, events.MAIL_CAPTURED, {"mail_id": 1})
        events.publish(conn, events.COPY_CHANGED, {"mail_id": 1})
        events.publish(conn, events.MAIL_CAPTURED, {"mail_id": 2})
    with store.batch() as conn:
        page = events.fetch(conn, "normalize", {events.MAIL_CAPTURED})
        assert [e.payload["mail_id"] for e in page.events] == [1, 2]
        events.advance(conn, "normalize", page.scanned_to)
    with store.batch() as conn:
        assert events.fetch(conn, "normalize", {events.MAIL_CAPTURED}).events == []


def test_cursor_not_moved_if_processing_fails(store: Store) -> None:
    with store.batch() as conn:
        events.publish(conn, events.MAIL_CAPTURED, {"mail_id": 1})
    with pytest.raises(RuntimeError), store.batch() as conn:
        page = events.fetch(conn, "normalize", {events.MAIL_CAPTURED})
        events.advance(conn, "normalize", page.scanned_to)
        raise RuntimeError("처리 실패")
    with store.batch() as conn:
        assert len(events.fetch(conn, "normalize", {events.MAIL_CAPTURED}).events) == 1


def test_cursor_never_moves_backwards(store: Store) -> None:
    with store.batch() as conn:
        events.advance(conn, "s", 10)
        events.advance(conn, "s", 3)
        assert events.cursor_of(conn, "s") == 10


def test_prune_keeps_events_not_yet_seen_by_all(store: Store) -> None:
    with store.batch() as conn:
        for i in range(4):
            events.publish(conn, events.MAIL_CAPTURED, {"mail_id": i})
        events.advance(conn, "fast", 4)
        events.advance(conn, "slow", 2)
        deleted = events.prune(conn, older_than="9999-01-01T00:00:00Z")
    assert deleted == 2
    remaining = [r["id"] for r in store.writer.execute("SELECT id FROM event ORDER BY id")]
    assert remaining == [3, 4]
