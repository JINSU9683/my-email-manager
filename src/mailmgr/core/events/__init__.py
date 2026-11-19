"""이벤트 아웃박스.

이벤트는 메모리 호출이 아니라 데이터와 같은 트랜잭션에 기록하는 표다. 구독자는 자기 커서(마지막으로
훑은 이벤트 번호)를 갖고, 처리 결과와 커서를 한 트랜잭션에 저장한다. 그래서 커밋 직후 프로세스가 죽어도
이벤트가 사라지지 않고, 재시작하면 이어서 처리된다(docs/design-docs/module-structure-design.md).
구독 처리는 같은 이벤트를 두 번 받아도 결과가 같아야 한다(멱등).
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Any

from mailmgr.core.store.db import now_utc

# 이벤트 이름(기능 모듈이 공유하는 유일한 약속)
MAIL_CAPTURED = "mail.captured"
MAIL_NORMALIZED = "mail.normalized"
MAIL_TRIAGED = "mail.triaged"
MAIL_INTERPRETED = "mail.interpreted"
THREAD_INTERPRETED = "thread.interpreted"
ATTACHMENT_TEXT_READY = "attachment.text_ready"
COPY_CHANGED = "copy.changed"
DECISION_ANSWERED = "decision.answered"
MAIL_PURGED = "mail.purged"

ALL_TYPES = frozenset(
    {
        MAIL_CAPTURED,
        MAIL_NORMALIZED,
        MAIL_TRIAGED,
        MAIL_INTERPRETED,
        THREAD_INTERPRETED,
        ATTACHMENT_TEXT_READY,
        COPY_CHANGED,
        DECISION_ANSWERED,
        MAIL_PURGED,
    }
)


@dataclass(frozen=True)
class Event:
    id: int
    type: str
    payload: dict[str, Any]


@dataclass(frozen=True)
class EventPage:
    events: list[Event]  # 구독한 종류만
    scanned_to: int  # 이번에 훑은 마지막 이벤트 번호(구독하지 않은 종류 포함)


def publish(conn: sqlite3.Connection, type_: str, payload: Mapping[str, Any]) -> int:
    """열린 트랜잭션 안에서 이벤트를 기록한다. 데이터와 함께 커밋되거나 함께 되돌려진다."""
    if type_ not in ALL_TYPES:
        raise ValueError(f"알 수 없는 이벤트: {type_}")
    cur = conn.execute(
        "INSERT INTO event (type, payload, created_at) VALUES (?, ?, ?)",
        (type_, json.dumps(payload, ensure_ascii=False, sort_keys=True), now_utc()),
    )
    if cur.lastrowid is None:
        raise RuntimeError("이벤트 번호를 받지 못했다")
    return cur.lastrowid


def cursor_of(conn: sqlite3.Connection, subscriber: str) -> int:
    row = conn.execute(
        "SELECT last_event_id FROM event_cursor WHERE subscriber = ?", (subscriber,)
    ).fetchone()
    return int(row["last_event_id"]) if row else 0


def fetch(conn: sqlite3.Connection, subscriber: str, types: Collection[str], limit: int = 200) -> EventPage:
    """구독자 커서 다음부터 최대 `limit`개를 훑어 구독한 종류만 돌려준다."""
    after = cursor_of(conn, subscriber)
    rows = conn.execute(
        "SELECT id, type, payload FROM event WHERE id > ? ORDER BY id LIMIT ?", (after, limit)
    ).fetchall()
    events = [Event(r["id"], r["type"], json.loads(r["payload"])) for r in rows if r["type"] in types]
    return EventPage(events=events, scanned_to=rows[-1]["id"] if rows else after)


def advance(conn: sqlite3.Connection, subscriber: str, last_event_id: int) -> None:
    """처리 결과와 같은 트랜잭션에서 커서를 옮긴다. 뒤로는 옮기지 않는다."""
    conn.execute(
        "INSERT INTO event_cursor (subscriber, last_event_id) VALUES (?, ?)"
        " ON CONFLICT(subscriber) DO UPDATE SET last_event_id = MAX(last_event_id, excluded.last_event_id)",
        (subscriber, last_event_id),
    )


def pending_count(conn: sqlite3.Connection, subscriber: str, types: Collection[str]) -> int:
    """fetch와 같은 구독 종류 중 커서 뒤에 남은 사건만 센다(본문은 읽지 않는다)."""
    marks = ",".join("?" for _ in types)
    return int(
        conn.execute(
            f"SELECT COUNT(*) FROM event WHERE id>? AND type IN ({marks})",  # noqa: S608
            (cursor_of(conn, subscriber), *types),
        ).fetchone()[0]
    )


def unfinished(stage: str, types: Collection[str], version: str = "1") -> tuple[str, tuple[Any, ...]]:
    """기능이 고른 입력 사건 판의 완료 기록을 SQL 조건으로 노출한다. 바깥 메일 별칭은 m이다."""
    marks = ",".join("?" for _ in types)
    return (
        "NOT EXISTS (SELECT 1 FROM job_mail_done d WHERE d.stage=? AND d.mail_id=m.id AND d.version=?"  # noqa: S608
        " AND d.revision>=COALESCE((SELECT MAX(r.event_id) FROM event_mail_revision r"
        f" WHERE r.mail_id=m.id AND r.type IN ({marks})),0))",
        (stage, version, *types),
    )


def mark_done(
    conn: sqlite3.Connection,
    stage: str,
    mail_ids: Collection[int],
    types: Collection[str],
    version: str = "1",
    *,
    revision_limit: int = 2**63 - 1,
) -> None:
    """실제 항목 시도와 같은 트랜잭션에 입력 판을 저장한다. 실패 재시도는 이 기록을 우회한다."""
    marks = ",".join("?" for _ in types)
    query = (
        "INSERT INTO job_mail_done(stage,mail_id,version,revision) VALUES (?,?,?,MIN(COALESCE("  # noqa: S608
        f"(SELECT MAX(event_id) FROM event_mail_revision WHERE mail_id=? AND type IN ({marks})),0),?))"
        " ON CONFLICT(stage,mail_id) DO UPDATE SET version=excluded.version,revision=excluded.revision"
    )
    conn.executemany(query, [(stage, mid, version, mid, *types, revision_limit) for mid in mail_ids])


def unfinished_ids(
    conn: sqlite3.Connection,
    condition: tuple[str, tuple[Any, ...]],
    mail_ids: Collection[int],
    limit: int | None = None,
) -> list[int]:
    if not mail_ids:
        return []
    predicate, args = condition
    query = "SELECT m.id FROM mail m WHERE m.id IN (" + ",".join("?" for _ in mail_ids) + ") AND ("  # noqa: S608
    query += predicate + ") ORDER BY COALESCE(m.received_at,m.sent_at) DESC,m.id DESC LIMIT ?"
    return [int(r[0]) for r in conn.execute(query, (*mail_ids, *args, limit if limit is not None else -1))]


def prune(conn: sqlite3.Connection, *, older_than: str) -> int:
    """모든 구독자가 지나간 이벤트 중 `older_than`(UTC ISO)보다 오래된 것을 지운다."""
    row = conn.execute("SELECT MIN(last_event_id) AS m FROM event_cursor").fetchone()
    if row["m"] is None:
        return 0
    cur = conn.execute("DELETE FROM event WHERE id <= ? AND created_at < ?", (row["m"], older_than))
    return cur.rowcount
