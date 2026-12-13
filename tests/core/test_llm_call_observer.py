"""모델 호출 관찰 훅: 평가 칸 자동 조정이 받는 호출 결과 종류. 가짜 모델만 쓴다."""

from __future__ import annotations

import contextlib
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, HumanMessage

from mailmgr.core.config import default_config_store
from mailmgr.core.llm import LLM_MIGRATIONS
from mailmgr.core.llm import gateway as gw
from mailmgr.core.llm.config import Endpoint, EndpointKind, StageConfig, save_endpoint, save_stage
from mailmgr.core.llm.credentials import MemoryCredentialStore
from mailmgr.core.llm.rate_limit import RateLimiter
from mailmgr.core.store import Store

REMOTE = Endpoint("remote", EndpointKind.OPENAI, "http://remote.invalid/v1")


class _Status(Exception):
    def __init__(self, code: int) -> None:
        super().__init__("본문")
        self.status_code = code


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    store = Store(tmp_path)
    store.migrate(LLM_MIGRATIONS)
    save_endpoint(default_config_store(), REMOTE)
    save_stage(default_config_store(), StageConfig("probe", "remote", "m", retries=0))
    yield store.writer
    store.close()


def _gateway(*replies: Any) -> gw.LlmGateway:
    """replies를 차례로 돌려주거나 던지는 가짜 모델. 대기는 가짜 시계로 흘려보낸다."""
    queue = list(replies)
    now = [0.0]

    def sleep(seconds: float) -> None:
        now[0] += max(seconds, 0.01)

    class Fake(GenericFakeChatModel):
        def invoke(self, input: Any, *args: Any, **kwargs: Any) -> AIMessage:
            reply = queue.pop(0)
            if isinstance(reply, BaseException):
                raise reply
            return AIMessage(
                reply, usage_metadata={"input_tokens": 5, "output_tokens": 40, "total_tokens": 45}
            )

    limiter = RateLimiter(clock=lambda: now[0], sleep=sleep, wall_clock=lambda: 1_000_000.0 + now[0])
    return gw.LlmGateway(MemoryCredentialStore(), lambda *_: Fake(messages=iter([])), rate_limiter=limiter)


def _observed(conn: sqlite3.Connection, *replies: Any) -> list[gw.CallSignal]:
    seen: list[gw.CallSignal] = []
    with gw.observe_calls(seen.append), contextlib.suppress(Exception):  # 실패 호출도 관찰되는지만 본다
        _gateway(*replies).invoke(conn, "probe", [HumanMessage("질문")])
    return seen


def test_success_is_ok_with_endpoint_and_output_tokens(conn):
    (signal,) = _observed(conn, "답")
    assert (signal.endpoint, signal.outcome, signal.output_tokens) == ("remote", "ok", 40)
    assert signal.seconds >= 0


def test_server_429_absorbed_by_resend_is_retried_429(conn):
    (signal,) = _observed(conn, _Status(429), "답")
    assert signal.outcome == "retried_429"


def test_server_429_that_exhausts_resends_is_rate_limited(conn):
    seen: list[gw.CallSignal] = []
    with gw.observe_calls(seen.append), pytest.raises(Exception, match="요청 한도"):
        _gateway(_Status(429), _Status(429), _Status(429)).invoke(
            conn, "probe", [HumanMessage("질문")], wait_limit=600.0
        )
    assert [s.outcome for s in seen] == ["rate_limited"]


def test_5xx_and_timeout_are_separate_outcomes(conn):
    outcomes = [s.outcome for s in _observed(conn, _Status(503), _Status(503), _Status(503))]
    assert outcomes and set(outcomes) == {"server_error"}
    outcomes = [s.outcome for s in _observed(conn, *[httpx.ReadTimeout("x")] * 3)]
    assert outcomes and set(outcomes) == {"timeout"}


def test_format_failure_is_other_and_not_a_slot_signal(conn):
    (signal,) = _observed(conn, "")
    assert signal.outcome == "other"


def test_no_observer_means_no_notification_and_same_result(conn):
    seen: list[gw.CallSignal] = []
    with gw.observe_calls(seen.append):
        pass
    result = _gateway("답").invoke(conn, "probe", [HumanMessage("질문")])
    assert result.text == "답" and seen == []


def test_observer_failure_does_not_break_the_call(conn):
    def broken(_signal: gw.CallSignal) -> None:
        raise RuntimeError("관찰자 오류")

    with gw.observe_calls(broken):
        result = _gateway("답").invoke(conn, "probe", [HumanMessage("질문")])
    assert result.text == "답"


def test_timeout_clipped_by_remaining_budget_is_not_a_server_timeout(conn):
    """문항의 남은 시간으로 줄인 한도가 끝난 것은 서버 부하 신호가 아니다(칸을 줄이지 않는다)."""
    seen: list[gw.CallSignal] = []
    with gw.observe_calls(seen.append), contextlib.suppress(Exception):
        _gateway(httpx.ReadTimeout("x")).invoke(conn, "probe", [HumanMessage("질문")], wait_limit=1.0)
    assert [s.outcome for s in seen] == ["other"]
    assert gw._call_outcome("failed", httpx.ReadTimeout("x"), 0, clipped=True) == "other"
    assert gw._call_outcome("failed", httpx.ReadTimeout("x"), 0) == "timeout"
