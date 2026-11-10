"""사용자 규칙 저장과 조회. 옛 sender_rule은 마이그레이션에서만 사용한다."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import asdict
from typing import Any

from mailmgr.core.store import now_utc
from mailmgr.features.triage.domain.user_rules import Condition, UserRule, validate_rule


def rule_from_data(data: dict[str, Any]) -> UserRule:
    return UserRule(
        int(data.get("id", 0)),
        data["name"].strip(),
        bool(data.get("enabled", True)),
        int(data.get("position", 0)),
        tuple(
            Condition(c["kind"], tuple(v.strip() for v in c.get("values", []))) for c in data["conditions"]
        ),
        tuple(
            Condition(c["kind"], tuple(v.strip() for v in c.get("values", [])))
            for c in data.get("exceptions", [])
        ),
        data["state"],
    )


def load_rules(conn: sqlite3.Connection) -> list[UserRule]:
    return [
        rule_from_data(
            dict(r, conditions=json.loads(r["conditions"]), exceptions=json.loads(r["exceptions"]))
        )
        for r in conn.execute("SELECT * FROM user_rule ORDER BY position,id")
    ]


def save_rule(conn: sqlite3.Connection, rule: UserRule, rule_id: int | None = None) -> int:
    validate_rule(rule)
    now = now_utc()
    values = (
        rule.name,
        int(rule.enabled),
        json.dumps([asdict(c) for c in rule.conditions]),
        json.dumps([asdict(c) for c in rule.exceptions]),
        rule.state,
        now,
    )
    if rule_id is not None:
        if conn.execute("SELECT 1 FROM user_rule WHERE id=?", (rule_id,)).fetchone() is None:
            raise LookupError("규칙을 찾을 수 없습니다")
        conn.execute(
            "UPDATE user_rule SET name=?,enabled=?,conditions=?,exceptions=?,state=?,updated_at=? WHERE id=?",
            (*values, rule_id),
        )
        return rule_id
    position = conn.execute("SELECT COALESCE(MAX(position),0)+1 FROM user_rule").fetchone()[0]
    cur = conn.execute(
        "INSERT INTO user_rule(name,enabled,conditions,exceptions,state,updated_at,created_at,position)"
        " VALUES (?,?,?,?,?,?,?,?)",
        (*values, now, position),
    )
    if cur.lastrowid is None:
        raise RuntimeError("규칙 번호를 받지 못했습니다")
    return cur.lastrowid


def save_sender_rule(conn: sqlite3.Connection, sender: str, state: str) -> int:
    condition = (Condition("sender", (sender.strip().lower(),)),)
    for rule in load_rules(conn):
        if (
            len(rule.conditions) == 1
            and rule.conditions[0].kind == "sender"
            and tuple(v.strip().casefold() for v in rule.conditions[0].values) == condition[0].values
            and not rule.exceptions
        ):
            conn.execute("UPDATE user_rule SET state=?,updated_at=? WHERE id=?", (state, now_utc(), rule.id))
            return rule.id
    rid = save_rule(conn, UserRule(0, f"보낸 사람: {sender}"[:100], True, 0, condition, (), state))
    conn.execute("UPDATE user_rule SET position=(SELECT MIN(position)-1 FROM user_rule) WHERE id=?", (rid,))
    return rid


def reorder_rules(conn: sqlite3.Connection, ids: list[int]) -> None:
    current = {r.id for r in load_rules(conn)}
    if len(ids) != len(current) or set(ids) != current:
        raise ValueError("현재 규칙을 빠짐없이 한 번씩 지정하세요")
    conn.executemany(
        "UPDATE user_rule SET position=?,updated_at=? WHERE id=?",
        [(i, now_utc(), rid) for i, rid in enumerate(ids)],
    )


def rule_name(conn: sqlite3.Connection, rule_id: str | None, reason: str | None = None) -> str | None:
    if rule_id and rule_id.startswith("user_rule:"):
        row = conn.execute("SELECT name FROM user_rule WHERE id=?", (rule_id.partition(":")[2],)).fetchone()
        return str(row[0]) if row else (reason or "삭제된 등재 규칙")
    if rule_id and rule_id.startswith("sender_rule:"):
        return "보낸 사람: " + rule_id.partition(":")[2]
    return None
