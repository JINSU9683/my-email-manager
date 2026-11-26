"""연결 시험의 중지와 시간 상한(초기 구축 설계 "시험 중지와 시간 상한").

중지를 누르면 진행 중인 모델 요청을 기다리지 않고 바로 끊는다. 모델 하나는 30초를 넘기지 않는다.
"""

from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path
from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from mailmgr.core.llm import DataClass, Endpoint, EndpointKind, LlmGateway, MemoryCredentialStore, StageConfig
from mailmgr.core.llm.gateway import CONNECTION_TEST_TIMEOUT

LOCAL = Endpoint("ollama", EndpointKind.OPENAI, "http://127.0.0.1:11434", frozenset(DataClass))


class SlowChat(BaseChatModel):
    """응답까지 seconds초가 걸리는 가짜 모델. 비동기 호출이 취소되면 cancelled를 세운다."""

    seconds: float = 30.0
    cancelled: bool = False

    @property
    def _llm_type(self) -> str:
        return "slow-fake"

    def _generate(
        self, messages: list[BaseMessage], stop: Any = None, run_manager: Any = None, **_: Any
    ) -> ChatResult:
        time.sleep(self.seconds)
        return ChatResult(generations=[ChatGeneration(message=AIMessage("pong"))])

    async def _agenerate(
        self, messages: list[BaseMessage], stop: Any = None, run_manager: Any = None, **_: Any
    ) -> ChatResult:
        try:
            await asyncio.sleep(self.seconds)
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        return ChatResult(generations=[ChatGeneration(message=AIMessage("pong"))])


def gateway_with(chat: SlowChat, tmp_path: Path, seen: list[StageConfig] | None = None) -> LlmGateway:
    def factory(ep: Endpoint, st: StageConfig, api_key: str | None) -> BaseChatModel:
        if seen is not None:
            seen.append(st)
        return chat

    return LlmGateway(MemoryCredentialStore(), tmp_path / "logs", factory)


def test_stop_aborts_the_request_in_flight(tmp_path: Path) -> None:
    chat = SlowChat(seconds=30)
    stopped = threading.Event()
    threading.Timer(0.3, stopped.set).start()
    started = time.perf_counter()

    ok, _, detail = asyncio.run(
        gateway_with(chat, tmp_path).atest_endpoint(LOCAL, "big", cancelled=stopped.is_set)
    )

    assert time.perf_counter() - started < 3
    assert not ok and detail == "중지함"
    assert chat.cancelled  # 요청 작업을 취소했다(HTTP 연결을 닫는다)


def test_model_over_time_limit_fails_as_timeout(tmp_path: Path) -> None:
    chat = SlowChat(seconds=30)
    started = time.perf_counter()

    ok, _, detail = asyncio.run(gateway_with(chat, tmp_path).atest_endpoint(LOCAL, "big", timeout=0.3))

    assert time.perf_counter() - started < 3
    assert not ok and detail == "시간 초과(0.3초)"
    assert chat.cancelled


def test_fast_model_passes_and_requests_carry_the_time_limit(tmp_path: Path) -> None:
    seen: list[StageConfig] = []
    ok, _, detail = asyncio.run(
        gateway_with(SlowChat(seconds=0), tmp_path, seen).atest_endpoint(LOCAL, "small")
    )
    assert ok and detail == "pong"
    # 시간 상한은 모델 클라이언트에도 준다(CLI는 이 값으로 프로세스를 끝낸다).
    assert CONNECTION_TEST_TIMEOUT == 30 and seen[0].timeout == 30
    gateway_with(SlowChat(seconds=0), tmp_path, seen).test_endpoint(LOCAL, "small")
    assert seen[-1].timeout == 30
