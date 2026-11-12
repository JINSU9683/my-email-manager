"""사내·외부 API의 문맥 길이 초과 방지(회사 PC: "(17483>8192)" 호출 실패)."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage

from mailmgr.core.config import default_config_store
from mailmgr.core.llm import (
    LLM_MIGRATIONS,
    DataClass,
    Endpoint,
    EndpointKind,
    LlmGateway,
    MemoryCredentialStore,
    StageConfig,
    save_endpoint,
    save_stage,
)
from mailmgr.core.llm.gateway import context_overflow, input_limit
from mailmgr.core.store import Store

LOCAL = Endpoint(
    "ollama", EndpointKind.OPENAI, "http://127.0.0.1:11434", frozenset(DataClass), credential_name=None
)
COMPANY = Endpoint(
    "company",
    EndpointKind.OPENAI,
    "https://llm.example.invalid/v1",
    frozenset(DataClass),
    credential_name=None,
)


class OverflowError400(Exception):
    status_code = 400


class Limited:
    """입력 글자×1.5가 한도를 넘으면 사내 게이트웨이처럼 길이 초과로 거부하는 가짜 모델."""

    def __init__(self, max_tokens: int = 8192, tokens_per_char: float = 1.5) -> None:
        self.max_tokens, self.ratio = max_tokens, tokens_per_char
        self.sent: list[int] = []

    def __call__(self, ep: Endpoint, st: StageConfig, api_key: str | None) -> BaseChatModel:
        outer = self

        class Fake(GenericFakeChatModel):
            def invoke(self, input: Any, *args: Any, **kwargs: Any) -> AIMessage:
                chars = sum(len(str(m.content)) for m in input)
                outer.sent.append(chars)
                tokens = int(chars * outer.ratio)
                if tokens > outer.max_tokens:
                    raise OverflowError400(
                        "Token indices sequence length is longer than the specified maximum sequence"
                        f" length for this model ({tokens}>{outer.max_tokens})"
                    )
                return AIMessage("설명")

        return Fake(messages=iter([]))


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    store = Store(tmp_path)
    store.migrate(LLM_MIGRATIONS)
    with store.batch():
        save_endpoint(default_config_store(), LOCAL)
        save_endpoint(default_config_store(), COMPANY)
        save_stage(
            default_config_store(),
            StageConfig("describe", "company", "m", system_prompt="요약하라", max_tokens=1024),
        )
        save_stage(default_config_store(), StageConfig("describe_local", "ollama", "m", max_tokens=1024))
    yield store.writer
    store.close()


def _fit(document: str) -> Any:
    def fit(limit: int) -> Sequence[BaseMessage]:
        return [HumanMessage(document[: min(12000, limit)])]

    return fit


@pytest.mark.parametrize(
    ("detail", "expected"),
    [
        (
            "Token indices sequence length is longer than the specified maximum sequence length"
            " for this model (17483>8192)",
            (17483, 8192),
        ),
        (
            "This model's maximum context length is 8192 tokens. However, you requested 17483 tokens",
            (17483, 8192),
        ),
        (
            "Input validation error: `inputs` tokens + `max_new_tokens` must be <= 8192. Given: 17483",
            (17483, 8192),
        ),
        ("context_length_exceeded", (0, 0)),
        ("rate limit", None),
    ],
)
def test_context_overflow_reads_requested_and_limit(detail: str, expected: tuple[int, int] | None) -> None:
    assert context_overflow(detail) == expected


def test_company_input_is_cut_to_context_before_sending(conn: sqlite3.Connection, tmp_path: Path) -> None:
    model = Limited()
    gw = LlmGateway(MemoryCredentialStore(), tmp_path, model)
    document = "가" * 12000  # 회사 PC에서 17,483토큰으로 거부된 첨부 설명 크기
    result = gw.invoke(conn, "describe", [HumanMessage(document)], DataClass.COMPANY_MAIL, fit=_fit(document))
    assert result.status == "done" and result.attempts == 1
    assert model.sent[0] * 1.5 <= 8192 - 1024
    assert input_limit(COMPANY, StageConfig("describe", "company", "m", max_tokens=1024)) < 12000


def test_overflow_reply_shrinks_by_reported_ratio_and_retries(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    # 실제 토크나이저가 어림(글자당 1.5)보다 훨씬 촘촘해도 서버가 알려 준 길이로 맞춘다.
    model = Limited(tokens_per_char=3.0)
    gw = LlmGateway(MemoryCredentialStore(), tmp_path, model)
    document = "가" * 12000
    result = gw.invoke(conn, "describe", [HumanMessage(document)], DataClass.COMPANY_MAIL, fit=_fit(document))
    assert result.status == "done" and result.attempts == 2
    assert model.sent[1] < model.sent[0]
    statuses = [row[0] for row in conn.execute("SELECT status FROM ai_run ORDER BY id")]
    assert statuses == ["failed", "done"]


def test_local_ollama_keeps_stage_caps(conn: sqlite3.Connection, tmp_path: Path) -> None:
    model = Limited(max_tokens=10**9)
    gw = LlmGateway(MemoryCredentialStore(), tmp_path, model)
    document = "가" * 20000
    gw.invoke(conn, "describe_local", [HumanMessage(document)], DataClass.COMPANY_MAIL, fit=_fit(document))
    assert model.sent == [12000]  # Ollama는 num_ctx를 넘는 앞부분을 스스로 자르므로 예전 상한 그대로


def test_without_fit_messages_are_sent_unchanged(conn: sqlite3.Connection, tmp_path: Path) -> None:
    model = Limited(max_tokens=10**9)
    gw = LlmGateway(MemoryCredentialStore(), tmp_path, model)
    gw.invoke(conn, "describe", [HumanMessage("짧은 질문")], DataClass.COMPANY_MAIL)
    assert model.sent == [len("요약하라") + len("짧은 질문")]
