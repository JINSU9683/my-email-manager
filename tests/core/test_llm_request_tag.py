"""평가 요청 꼬리표(X-Request-Tag)·429 숫자 칸·감싼 예외 클래스 이름. 가짜 모델·가짜 HTTP만 쓴다."""

from __future__ import annotations

import contextlib
import json
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import openai
import pytest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, HumanMessage

from mailmgr.core.config import default_config_store
from mailmgr.core.llm import LLM_MIGRATIONS
from mailmgr.core.llm import gateway as gw
from mailmgr.core.llm.config import (
    Endpoint,
    EndpointKind,
    StageConfig,
    list_endpoints,
    save_endpoint,
    save_stage,
)
from mailmgr.core.llm.credentials import MemoryCredentialStore
from mailmgr.core.llm.rate_limit import RateLimiter
from mailmgr.core.store import Store

TAGGED = Endpoint("remote", EndpointKind.OPENAI, "http://remote.invalid/v1", request_tag=True)
SECRET = "sk-비밀-키-값"  # noqa: S105 - 가짜 값, 저장되지 않는지 확인용
HEADER_SECRET = "sk-test-secret-123"  # noqa: S105 - 가짜 값


class _Status(Exception):
    def __init__(self, code: int, headers: dict[str, str] | None = None) -> None:
        super().__init__(f"본문 {SECRET}")
        self.status_code = code
        self.response = httpx.Response(code, headers=headers or {})


def _connection_error() -> openai.APIConnectionError:
    try:
        try:
            raise httpx.RemoteProtocolError(f"메일 본문 {SECRET}")
        except httpx.RemoteProtocolError as inner:
            raise openai.APIConnectionError(request=httpx.Request("POST", "http://remote.invalid")) from inner
    except openai.APIConnectionError as exc:
        return exc


def _store(tmp_path: Path, endpoint: Endpoint) -> Iterator[sqlite3.Connection]:
    store = Store(tmp_path)
    store.migrate(LLM_MIGRATIONS)
    save_endpoint(default_config_store(), endpoint)
    save_stage(default_config_store(), StageConfig("probe", "remote", "m", retries=0))
    yield store.writer
    store.close()


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    yield from _store(tmp_path, TAGGED)


def _gateway(*replies: Any, seen: list[dict[str, Any]] | None = None) -> gw.LlmGateway:
    """replies를 차례로 돌려주거나 던지는 가짜 모델. 받은 호출 인자를 seen에 모은다."""
    queue = list(replies)
    now = [0.0]

    def sleep(seconds: float) -> None:
        now[0] += max(seconds, 0.01)

    class Fake(GenericFakeChatModel):
        def invoke(self, input: Any, *args: Any, **kwargs: Any) -> AIMessage:
            if seen is not None:
                seen.append(kwargs)
            reply = queue.pop(0)
            if isinstance(reply, BaseException):
                raise reply
            return AIMessage(reply, usage_metadata={"input_tokens": 5, "output_tokens": 4, "total_tokens": 9})

    limiter = RateLimiter(clock=lambda: now[0], sleep=sleep, wall_clock=lambda: 1_000_000.0 + now[0])
    return gw.LlmGateway(MemoryCredentialStore(), lambda *_: Fake(messages=iter([])), rate_limiter=limiter)


def _params(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return [json.loads(r[0]) for r in conn.execute("SELECT params FROM ai_run ORDER BY id")]


def _raw_rows(conn: sqlite3.Connection) -> str:
    return json.dumps([list(r) for r in conn.execute("SELECT * FROM ai_run")], ensure_ascii=False)


# --- 꼬리표 ---


def test_product_path_sends_no_tag_header(conn):
    seen: list[dict[str, Any]] = []
    _gateway("답", seen=seen).invoke(conn, "probe", [HumanMessage("질문")])
    assert seen == [{}]


def test_evaluation_scope_tags_every_send_with_attempt_number(conn):
    seen: list[dict[str, Any]] = []
    with gw.request_tag_scope("bl1213.r2-QA-V12-N-03"):
        _gateway(_Status(429, {"retry-after": "1"}), "답", seen=seen).invoke(
            conn, "probe", [HumanMessage("질문")]
        )
    tags = [kw["extra_headers"][gw.REQUEST_TAG_HEADER] for kw in seen]
    assert tags == ["bl1213.r2-QA-V12-N-03-a1", "bl1213.r2-QA-V12-N-03-a2"]


def test_tag_keeps_only_allowed_characters_and_128_chars(conn):
    seen: list[dict[str, Any]] = []
    with gw.request_tag_scope("측정 bl/1213:" + "x" * 300):
        _gateway("답", seen=seen).invoke(conn, "probe", [HumanMessage("질문")])
    tag = seen[0]["extra_headers"][gw.REQUEST_TAG_HEADER]
    assert len(tag) <= gw.REQUEST_TAG_MAX
    assert tag.startswith("bl1213xxx") and tag.endswith("-a1")
    assert gw.clean_request_tag("질문 내용만") is None


def test_endpoint_without_request_tag_gets_no_header_even_in_evaluation(tmp_path):
    for conn in _store(tmp_path, Endpoint("remote", EndpointKind.OPENAI, "http://remote.invalid/v1")):
        seen: list[dict[str, Any]] = []
        with gw.request_tag_scope("run-QA-1"):
            _gateway("답", seen=seen).invoke(conn, "probe", [HumanMessage("질문")])
        assert seen == [{}]


def test_tag_header_reaches_the_wire_only_in_evaluation(conn):
    """실제 ChatOpenAI가 extra_headers를 HTTP 요청 헤더로 보내는지 가짜 전송층으로 확인한다."""
    from langchain_openai import ChatOpenAI

    got: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        got.append(request.headers.get(gw.REQUEST_TAG_HEADER))
        return httpx.Response(
            200,
            json={
                "id": "c1",
                "object": "chat.completion",
                "created": 0,
                "model": "m",
                "choices": [
                    {"index": 0, "message": {"role": "assistant", "content": "답"}, "finish_reason": "stop"}
                ],
                "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4},
            },
        )

    def factory(*_: Any) -> ChatOpenAI:
        return ChatOpenAI(
            model="m",
            api_key="not-needed",
            base_url="http://remote.invalid/v1",
            max_retries=0,
            http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        )

    gateway = gw.LlmGateway(MemoryCredentialStore(), factory, rate_limiter=RateLimiter())
    gateway.invoke(conn, "probe", [HumanMessage("질문")])
    with gw.request_tag_scope("run.r1-QA-1"):
        gateway.invoke(conn, "probe", [HumanMessage("질문")])
    assert got == [None, "run.r1-QA-1-a1"]


def test_saved_endpoint_writes_request_tag_only_when_on(tmp_path):
    config = default_config_store()
    save_endpoint(config, Endpoint("off", EndpointKind.OPENAI, "http://a.invalid/v1"))
    save_endpoint(config, Endpoint("on", EndpointKind.OPENAI, "http://b.invalid/v1", request_tag=True))
    rows = {row["name"]: row for row in config.get("llm.endpoints", [])}
    assert "request_tag" not in rows["off"] and rows["on"]["request_tag"] is True
    loaded = {ep.name: ep for ep in list_endpoints(config)}
    assert loaded["on"].request_tag and not loaded["off"].request_tag
    save_endpoint(config, Endpoint("on", EndpointKind.OPENAI, "http://b.invalid/v1"))
    assert "request_tag" not in {row["name"]: row for row in config.get("llm.endpoints", [])}["on"]


# --- 429 숫자 칸 ---


def test_429_keeps_only_numeric_fields_never_raw_headers(conn):
    headers = {
        "retry-after": "12",
        "retry-after-ms": "12000",
        "x-proxy-keys-available": "3",
        "x-ratelimit-reset-requests": "6s",
        "authorization": f"Bearer {HEADER_SECRET}",
    }
    _gateway(_Status(429, headers), "답").invoke(conn, "probe", [HumanMessage("질문")])
    (params,) = _params(conn)
    (event,) = params["rate_429"]
    assert event["retry_after_s"] == 12.0 and event["retry_after_ms"] == 12000.0
    assert event["keys_available"] == 3 and event["next_status"] == "ok"
    assert event["waited_s"] >= 0
    assert set(event) == {"retry_after_s", "retry_after_ms", "keys_available", "waited_s", "next_status"}
    raw = _raw_rows(conn)
    assert HEADER_SECRET not in raw and SECRET not in raw and "Bearer" not in raw and "x-ratelimit" not in raw


def test_429_values_that_are_not_numbers_are_dropped(conn):
    headers = {"retry-after": "Thu, 01 Jan 1970 00:00:00 GMT", "x-proxy-keys-available": "many"}
    _gateway(_Status(429, headers), "답").invoke(conn, "probe", [HumanMessage("질문")])
    (event,) = _params(conn)[0]["rate_429"]
    assert (
        event["retry_after_s"] is None and event["retry_after_ms"] is None and event["keys_available"] is None
    )
    assert "1970" not in _raw_rows(conn) and "many" not in _raw_rows(conn)


def test_429_next_status_records_the_following_send(conn):
    with contextlib.suppress(Exception):
        _gateway(_Status(429), _Status(500), "답").invoke(conn, "probe", [HumanMessage("질문")])
    first = _params(conn)[0]["rate_429"]
    assert first[0]["next_status"] == 500


def test_no_429_means_no_rate_fields(conn):
    _gateway("답").invoke(conn, "probe", [HumanMessage("질문")])
    assert "rate_429" not in _params(conn)[0]


# --- 감싼 예외 클래스 이름 ---


def test_connection_error_records_cause_class_names_without_message(conn):
    with contextlib.suppress(Exception):
        _gateway(_connection_error(), _connection_error(), _connection_error()).invoke(
            conn, "probe", [HumanMessage("질문")]
        )
    params = _params(conn)
    assert params[0]["cause_types"] == ["httpx.RemoteProtocolError"]
    raw = _raw_rows(conn)
    assert SECRET not in raw and "메일 본문" not in raw


def test_cause_types_are_capped_and_filtered():
    err: BaseException = ValueError("x")
    for _ in range(5):
        try:
            raise RuntimeError("y") from err
        except RuntimeError as exc:
            err = exc
    assert len(gw.cause_types(err)) == gw.CAUSE_TYPES_MAX
    assert all(name.replace(".", "").replace("_", "").isalnum() for name in gw.cause_types(err))
    assert gw.cause_types(ValueError("단독")) == []


# --- 평가 실행이 문항마다 꼬리표 범위를 연다 ---


def test_collect_answers_scopes_tag_by_report_name_and_question(tmp_path):
    from mailmgr.features.qa import evaluation
    from mailmgr.features.qa.evaluation import Question, QuestionTurn

    prefixes: list[str | None] = []

    def answer(q: Question, _stopping: Any) -> dict[str, Any]:
        state = gw._request_tag.get()
        prefixes.append(state.prefix if state is not None else None)
        return {"id": q.id}

    questions = [Question(f"QA-{n}", "t", (QuestionTurn("질문"),)) for n in (1, 2)]
    evaluation.collect_answers(
        questions,
        answer,
        lambda _q, _row: False,
        settings={},
        report=tmp_path / "bl1213.r2.jsonl",
        resume=False,
        lanes=None,
        cancel_running=lambda: None,
    )
    assert prefixes == ["bl1213.r2-QA-1", "bl1213.r2-QA-2"]
    assert gw._request_tag.get() is None
