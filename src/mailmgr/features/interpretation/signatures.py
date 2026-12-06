"""서명 칸 나누기 작업(설계: design-docs/address-book-design.md 2절).

주소록의 서로 다른 서명 글(해시)마다 한 번 LLM으로 기관·부서·직함을 나누고 `signature_fields`에 둔다.
LLM이 형식에 맞게 답하지 못하면 규칙 값을 `failed`로, 연결이 없으면 규칙 값을 `done`으로 남긴다.
해석 시간대를 따른다.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from datetime import datetime
from functools import partial
from typing import Any

from langchain_core.messages import HumanMessage

from mailmgr.core.contacts import SignatureFields, split_signature_rule
from mailmgr.core.jobs import STOP_GRACE_SECONDS, BatchContext, BatchResult, OutsideWork
from mailmgr.core.llm import LlmGateway
from mailmgr.core.llm.defaults import package_prompt
from mailmgr.core.llm.prompts import prompt_version
from mailmgr.core.store import now_utc
from mailmgr.features.interpretation.domain.signatures import parse_signature_reply
from mailmgr.features.interpretation.domain.window import (
    InterpretationSchedule,
    InterpretationWindow,
    can_start,
)
from mailmgr.features.interpretation.service import Release, _OutsideCalls

SIGNATURES = "interpretation.signatures"
SIGNATURE_STAGE = "signature_fields"


def _pending(conn: sqlite3.Connection, retry: bool, seen: list[str]) -> list[sqlite3.Row]:
    """나눌 서명: 아직 결과가 없거나, 다시 시도면 실패한 것. 서명마다 가장 최근 쓴 사람의 이름을 붙인다."""
    condition = "f.status='failed'" if retry else "f.sig_hash IS NULL"
    marks = ",".join("?" for _ in seen)
    skip = f" AND s.sig_hash NOT IN ({marks})" if seen else ""
    return conn.execute(
        # 묶음 안의 MAX와 함께 고른 열은 SQLite에서 그 최댓값 줄의 값이다(가장 최근 쓴 사람).
        "SELECT s.sig_hash,s.signature,c.names,MAX(COALESCE(s.last_at,'')) AS at"  # noqa: S608 - 고정 SQL
        " FROM contact_signature s JOIN contact c ON c.address=s.address"
        " LEFT JOIN signature_fields f ON f.sig_hash=s.sig_hash"
        f" WHERE {condition}{skip}"
        " GROUP BY s.sig_hash ORDER BY at DESC, s.sig_hash",
        seen,
    ).fetchall()


class SignaturesJob(_OutsideCalls):
    kind = SIGNATURES

    def __init__(
        self,
        gateway: LlmGateway | None,
        release: Release | None = None,
        *,
        window: InterpretationWindow | InterpretationSchedule | None = None,
        acquire_model: Callable[[str], None] | None = None,
        clock: Callable[[], datetime] = datetime.now,
        outside: OutsideWork | None = None,
        stop_grace: float = STOP_GRACE_SECONDS,
    ) -> None:
        self.gateway, self.release, self.acquire_model = gateway, release, acquire_model
        self.window, self.clock = window or InterpretationWindow(), clock
        self.outside = outside or OutsideWork(stop_grace)
        self._called = False

    def finish(self) -> None:
        self.outside.clear()
        self._called = False

    def run_batch(self, ctx: BatchContext, cursor: Any | None) -> BatchResult:
        with self.outside.attempt():
            return self._run_batch(ctx, cursor)

    def _run_batch(self, ctx: BatchContext, cursor: Any | None) -> BatchResult:
        retry = bool(ctx.params.get("retry_failed"))
        state = dict(cursor or {})
        seen = list(state.get("seen", [])) if retry else []
        # 사용자가 누른 다시 시도는 시간대를 따르지 않는다(해석 단계와 같다).
        # 지금 AI 정리(ignore_window)도 시간대를 따르지 않는다(가져오기 초기화 설계 2절).
        deferred = (
            not retry
            and not ctx.params.get("ignore_window")
            and not self.outside.remember(
                ("window",), lambda: can_start(self.window, self.clock(), ctx.params.get("stop_at"))
            )
        )
        pending = _pending(ctx.conn, retry, seen)
        if deferred or not pending:
            if self._called and self.release:
                self.release(ctx.conn, SIGNATURE_STAGE)
                self._called = False
            done = {"deferred": deferred, "remaining": len(pending), "seen": seen}
            return BatchResult(done, 0, True, remaining=len(pending))
        row = pending[0]
        self._split(ctx.conn, str(row["sig_hash"]), str(row["signature"]), json.loads(row["names"] or "[]"))
        seen.append(str(row["sig_hash"]))
        left = len(pending) - 1
        return BatchResult({"deferred": False, "remaining": left, "seen": seen}, 1, False, remaining=left)

    def _split(self, conn: sqlite3.Connection, digest: str, signature: str, names: list[str]) -> None:
        rule = split_signature_rule(signature, names)
        fields, method, status, model, run_id, version = rule, "rule", "done", None, None, None
        if self.gateway is not None:
            if self.acquire_model:
                self.outside.get(
                    ("acquire", SIGNATURE_STAGE), partial(self.acquire_model, SIGNATURE_STAGE), thread=False
                )
            message = HumanMessage(
                json.dumps({"name": names[0] if names else "", "signature": signature}, ensure_ascii=False)
            )
            result = self._invoke(conn, SIGNATURE_STAGE, [message], validate=parse_signature_reply)
            self._called = True
            model, run_id = result.model, result.ai_run_id
            version = prompt_version(package_prompt(SIGNATURE_STAGE), None)
            if result.status == "done":
                fields, method = parse_signature_reply(result.text), "llm"
            else:
                status = "failed"
        _save(conn, digest, fields, method, status, model, run_id, version)


def _save(
    conn: sqlite3.Connection,
    digest: str,
    fields: SignatureFields,
    method: str,
    status: str,
    model: str | None,
    run_id: int | None,
    version: str | None,
) -> None:
    conn.execute(
        "INSERT INTO signature_fields(sig_hash,org,dept,title,method,status,model,ai_run_id,prompt_version,"
        "updated_at) VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(sig_hash) DO UPDATE SET org=excluded.org,"
        " dept=excluded.dept, title=excluded.title, method=excluded.method, status=excluded.status,"
        " model=excluded.model, ai_run_id=excluded.ai_run_id, prompt_version=excluded.prompt_version,"
        " updated_at=excluded.updated_at",
        (digest, fields.org, fields.dept, fields.title, method, status, model, run_id, version, now_utc()),
    )
