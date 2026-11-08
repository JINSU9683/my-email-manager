"""판단함·제외함 API. 쓰기는 짧은 트랜잭션 하나로 한다(모듈 구조 설계 "실행 모델")."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from mailmgr.core.store import Store
from mailmgr.features.triage.service import (
    answer_request,
    auto_excluded_since,
    get_notice,
    set_override,
    suggested_choice,
    surface_requests,
)

SAMPLE_MAILS = 5
LAST_NOTICE_KEY = "last_notified_at"  # app.assembly.LAST_NOTICE와 같은 키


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


def make_router(get_store: Callable[[], Store]) -> APIRouter:
    """엔드포인트는 async다: 저장소 연결을 연 이벤트 루프 스레드에서 돌아야 한다."""
    r = APIRouter(prefix="/api", tags=["triage"])

    @r.get("/decisions")
    async def decisions() -> dict[str, Any]:
        store = get_store()
        with store.batch() as conn:
            surface_requests(conn, datetime.now(UTC))
        conn = store.writer
        items = []
        for q in conn.execute(
            "SELECT * FROM decision_request WHERE status = 'open' AND shown_at IS NOT NULL"
            " ORDER BY shown_at, id"
        ).fetchall():
            mails = conn.execute(
                "SELECT m.id, m.subject, m.sent_at, rm.reason FROM decision_request_mail rm"
                " JOIN mail m ON m.id = rm.mail_id WHERE rm.request_id = ? ORDER BY m.sent_at DESC",
                (q["id"],),
            ).fetchall()
            items.append(
                {
                    "id": q["id"],
                    "title": q["title"],
                    "sender": q["group_key"],
                    "default_state": q["default_state"],
                    "expires_at": q["expires_at"],
                    "mail_count": len(mails),
                    "mails": [dict(m) for m in mails[:SAMPLE_MAILS]],
                    "suggested": suggested_choice(conn, q["group_key"]),
                }
            )
        recent_excluded = len(auto_excluded_since(conn, _days_ago(7)))
        waiting = conn.execute(
            "SELECT COUNT(*) FROM decision_request WHERE status = 'open' AND shown_at IS NULL"
        ).fetchone()[0]
        return {"items": items, "waiting": waiting, "recent_excluded": recent_excluded}

    @r.post("/decisions/{request_id}/answer")
    async def answer(request_id: int, body: AnswerIn) -> dict[str, str]:
        store = get_store()
        try:
            with store.batch() as conn:
                answer_request(conn, request_id, body.choice, note=body.note, make_rule=body.make_rule)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {"status": "ok"}

    @r.get("/excluded")
    async def excluded() -> dict[str, Any]:
        store = get_store()
        since = get_notice(store.writer, LAST_NOTICE_KEY)
        rows = store.writer.execute(
            "SELECT m.id, m.subject, m.sender_name, m.sender_address, m.sent_at, s.source,"
            " t.reason, t.decided_at FROM mail_status s JOIN mail m ON m.id = s.mail_id"
            " LEFT JOIN triage_result t ON t.id = (SELECT MAX(id) FROM triage_result WHERE mail_id = m.id)"
            " WHERE s.state = 'excluded' ORDER BY t.decided_at DESC, m.sent_at DESC LIMIT 500"
        ).fetchall()
        items = []
        for x in rows:
            d = dict(x)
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
