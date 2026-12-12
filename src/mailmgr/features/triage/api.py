"""판단함·제외함 API. 쓰기는 짧은 트랜잭션 하나로 한다(모듈 구조 설계 "실행 모델")."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from collections.abc import Callable
from contextlib import closing
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from mailmgr.core.config.start_date import load_cutoff
from mailmgr.core.store import Store
from mailmgr.features.triage.domain.user_rules import UserRule, validate_rule
from mailmgr.features.triage.service import (
    answer_request,
    auto_excluded_since,
    get_notice,
    preview_apply,
    preview_rule,
    set_override,
    suggested_choice,
    surface_requests,
)
from mailmgr.features.triage.user_rules import delete_rule as remove_rule
from mailmgr.features.triage.user_rules import (
    load_rules,
    reorder_rules,
    rule_from_data,
    rule_name,
    rules_document,
    save_rule,
)

SAMPLE_MAILS = 5
LAST_NOTICE_KEY = "last_notified_at"  # app.assembly.LAST_NOTICE와 같은 키
logger = logging.getLogger(__name__)


def _days_ago(days: int) -> str:
    return (datetime.now(UTC) - timedelta(days=days)).isoformat(timespec="seconds").replace("+00:00", "Z")


def _within_days(iso: str | None, days: int) -> bool:
    return bool(iso) and str(iso) > _days_ago(days)


class AnswerIn(BaseModel):
    choice: Literal["indexed", "record_only", "excluded", "other"]
    note: str | None = Field(default=None, max_length=2000)
    make_rule: bool = False


class StateIn(BaseModel):
    state: Literal["indexed", "record_only", "excluded"]


class ConditionIn(BaseModel):
    kind: Literal[
        "sender",
        "recipient",
        "only_me",
        "to_me",
        "cc_me",
        "subject",
        "body",
        "subject_or_body",
        "has_attachment",
        "attachment_name",
        "folder",
    ]
    values: list[Annotated[str, Field(max_length=200)]] = Field(default_factory=list, max_length=20)


class RuleIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    enabled: bool = True
    conditions: list[ConditionIn] = Field(min_length=1, max_length=12)
    exceptions: list[ConditionIn] = Field(default_factory=list, max_length=12)
    state: Literal["indexed", "record_only", "excluded"]

    def rule(self) -> UserRule:
        try:
            rule = rule_from_data(self.model_dump())
            validate_rule(rule)
            return rule
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc


class OrderIn(BaseModel):
    ids: list[int] = Field(max_length=10000)


def make_router(get_store: Callable[[], Store]) -> APIRouter:
    """판단함·제외함·등재 규칙 API.

    `to_thread` 없이 `async def`인 경로는 아직 이벤트 루프에서 돈다. 새 경로는 `def`와 요청마다 연 연결로
    쓴다(docs/responsiveness-policy.md).
    """
    r = APIRouter(prefix="/api", tags=["triage"])

    @r.get("/rules")
    async def rules() -> dict[str, Any]:
        config = get_store().config
        times = {x["id"]: (x["created_at"], x["updated_at"]) for x in rules_document(config).get("rules", [])}
        return {
            "items": [
                dict(asdict(x), created_at=times[x.id][0], updated_at=times[x.id][1])
                for x in load_rules(config)
            ]
        }

    @r.post("/rules/preview")
    async def preview(body: RuleIn) -> dict[str, Any]:
        return preview_rule(get_store().writer, body.rule())

    @r.get("/rules/apply-preview")
    async def apply_preview() -> dict[str, int]:
        return preview_apply(get_store().writer, get_store().config)

    @r.post("/rules/reorder")
    async def reorder(body: OrderIn) -> dict[str, str]:
        try:
            reorder_rules(get_store().config, body.ids)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return {"status": "ok"}

    @r.post("/rules")
    async def create_rule(body: RuleIn) -> dict[str, int]:
        rid = save_rule(get_store().config, body.rule())
        return {"id": rid}

    @r.put("/rules/{rule_id}")
    async def update_rule(rule_id: int, body: RuleIn) -> dict[str, int]:
        try:
            save_rule(get_store().config, body.rule(), rule_id)
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc
        return {"id": rule_id}

    @r.delete("/rules/{rule_id}")
    async def delete_rule(rule_id: int) -> dict[str, str]:
        try:
            remove_rule(get_store().config, rule_id)
        except LookupError as exc:
            raise HTTPException(404, "규칙을 찾을 수 없습니다") from exc
        return {"status": "ok"}

    @r.get("/decisions")
    async def decisions() -> dict[str, Any]:
        base = get_store()
        data_dir, config = base.data_dir, base.config

        def load() -> dict[str, Any]:
            with closing(Store(data_dir, config=config)) as own:
                try:
                    with own.batch() as conn:
                        surface_requests(conn, datetime.now(UTC))
                except sqlite3.OperationalError as exc:
                    if "locked" not in str(exc) and "busy" not in str(exc):
                        raise
                    logger.warning("", extra={"safe_event": "decisions_surface_skipped"})
                with closing(own.reader()) as conn:
                    conn.execute("BEGIN")
                    try:
                        # 가져오기 시작일보다 이른·날짜 없는 메일은 판단함에서도 숨긴다(검색 설계 "② 필터").
                        cutoff = load_cutoff(config)
                        items = []
                        for q in conn.execute(
                            "SELECT * FROM decision_request WHERE status = 'open' AND shown_at IS NOT NULL"
                            " ORDER BY shown_at, id"
                        ).fetchall():
                            mails = conn.execute(
                                "SELECT m.id, m.subject, m.sent_at, rm.reason, t.rule_id,"
                                " t.reason AS triage_reason"
                                " FROM decision_request_mail rm"
                                " JOIN mail m ON m.id = rm.mail_id"
                                " LEFT JOIN triage_result t"
                                " ON t.id=(SELECT MAX(id) FROM triage_result WHERE mail_id=m.id)"
                                " WHERE rm.request_id = ?"
                                " AND (? IS NULL OR COALESCE(m.received_at, m.sent_at) >= ?)"
                                " ORDER BY m.sent_at DESC",
                                (q["id"], cutoff, cutoff),
                            ).fetchall()
                            if not mails:
                                continue
                            items.append(
                                {
                                    "id": q["id"],
                                    "title": q["title"],
                                    "sender": q["group_key"],
                                    "default_state": q["default_state"],
                                    "expires_at": q["expires_at"],
                                    "mail_count": len(mails),
                                    "mails": [
                                        dict(
                                            m,
                                            rule_name=rule_name(config, m["rule_id"], m["triage_reason"]),
                                        )
                                        for m in mails[:SAMPLE_MAILS]
                                    ],
                                    "suggested": suggested_choice(conn, q["group_key"]),
                                }
                            )
                        recent_excluded = len(auto_excluded_since(conn, _days_ago(7)))
                        waiting = conn.execute(
                            "SELECT COUNT(*) FROM decision_request WHERE status = 'open' AND shown_at IS NULL"
                        ).fetchone()[0]
                        return {"items": items, "waiting": waiting, "recent_excluded": recent_excluded}
                    finally:
                        if conn.in_transaction:
                            conn.execute("ROLLBACK")

        return await asyncio.to_thread(load)

    @r.post("/decisions/{request_id}/answer")
    async def answer(request_id: int, body: AnswerIn) -> dict[str, str]:
        base = get_store()
        data_dir, config = base.data_dir, base.config

        def save() -> None:
            with closing(Store(data_dir, config=config)) as own, own.batch() as conn:
                answer_request(
                    conn,
                    request_id,
                    body.choice,
                    note=body.note,
                    make_rule=body.make_rule,
                    config=config,
                )

        try:
            await asyncio.to_thread(save)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {"status": "ok"}

    @r.get("/excluded")
    async def excluded() -> dict[str, Any]:
        store = get_store()
        since = get_notice(store.writer, LAST_NOTICE_KEY)
        cutoff = load_cutoff(store.config)
        rows = store.writer.execute(
            "SELECT m.id, m.subject, m.sender_name, m.sender_address, m.sent_at, s.source,"
            " t.reason, t.rule_id, t.decided_at FROM mail_status s JOIN mail m ON m.id = s.mail_id"
            " LEFT JOIN triage_result t ON t.id = (SELECT MAX(id) FROM triage_result WHERE mail_id = m.id)"
            " WHERE s.state = 'excluded' AND (? IS NULL OR COALESCE(m.received_at, m.sent_at) >= ?)"
            " ORDER BY t.decided_at DESC, m.sent_at DESC LIMIT 500",
            (cutoff, cutoff),
        ).fetchall()
        items = []
        for x in rows:
            d = dict(x)
            d["rule_name"] = (
                rule_name(store.config, x["rule_id"], x["reason"]) if x["source"] == "rule" else None
            )
            # 아직 아침 알림으로 알리지 않은 자동 제외(또는 최근 7일)는 "새로" 표시
            d["recent"] = x["source"] == "llm" and (
                (since is None or (x["decided_at"] or "") > since) or _within_days(x["decided_at"], 7)
            )
            items.append(d)
        return {"items": items}

    @r.post("/mails/{mail_id}/triage")
    async def set_state(mail_id: int, body: StateIn) -> dict[str, str]:
        store = get_store()
        try:
            with store.batch() as conn:
                set_override(conn, mail_id, body.state)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {"status": "ok"}

    return r
