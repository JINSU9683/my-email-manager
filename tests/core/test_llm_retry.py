from __future__ import annotations

import io
import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, HumanMessage
from langchain_ollama import ChatOllama
from ollama import ResponseError

from mailmgr.app.assembly import LOCAL_ENDPOINT, open_store
from mailmgr.core.config import default_config_store
from mailmgr.core.jobs import BatchContext, BatchResult, JobRunner, JobState
from mailmgr.core.llm import (
    DataClass,
    LlmGateway,
    LlmUnavailable,
    MemoryCredentialStore,
    RateLimited,
    StageConfig,
    default_chat_factory,
    load_stage,
    save_stage,
)
from mailmgr.core.llm.gateway import InvalidResponse, _ollama_supports_thinking
from mailmgr.core.llm.rate_limit import RateLimiter
from mailmgr.features.interpretation.domain.rules import parse_mail_reply
from mailmgr.features.interpretation.service import _validate_vision

from .test_llm_rate_limit import Clock


@pytest.fixture(autouse=True)
def fake_retry_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("mailmgr.core.llm.gateway.PROCESS_RATE_LIMITER", Clock().limiter())


@pytest.mark.parametrize(
    "bad",
    [
        AIMessage(""),
        AIMessage("ok", response_metadata={"done_reason": "length"}),
        AIMessage("ok", response_metadata={"finish_reason": "length"}),
        AIMessage("ok", response_metadata={"stop_reason": "max_tokens"}),
        AIMessage("invalid json"),
        AIMessage(json.dumps({"summary": "x" * 101, "relations": []})),
    ],
)
def test_retries_validate_and_record_each_attempt(tmp_path: Path, bad: AIMessage) -> None:
    store = open_store(tmp_path)
    replies = iter([bad, AIMessage('{"summary":"요약","relations":[]}')])
    model = GenericFakeChatModel(messages=replies)
    gw = LlmGateway(MemoryCredentialStore(), tmp_path / "logs", lambda ep, st, key: model)
    result = gw.invoke(
        store.writer,
        "mail_interpretation",
        [HumanMessage("data")],
        DataClass.COMPANY_MAIL,
        validate=lambda text: parse_mail_reply(text, set()),
    )
    assert result.status == "done" and result.attempts == 2
    rows = store.writer.execute("SELECT status, attempt FROM ai_run ORDER BY id").fetchall()
    assert [tuple(r) for r in rows] == [("failed", 1), ("done", 2)]
    store.close()


@pytest.mark.parametrize(
    ("reply", "status"), [("", "failed"), ("no image", "refused"), ("text without description", "failed")]
)
def test_three_failures_stop_and_preserve_runs(tmp_path: Path, reply: str, status: str) -> None:
    store = open_store(tmp_path)
    model = GenericFakeChatModel(messages=iter([AIMessage(reply)] * 3))
    gw = LlmGateway(MemoryCredentialStore(), tmp_path / "logs", lambda ep, st, key: model)
    result = gw.invoke(
        store.writer, "image_text", [HumanMessage("data")], DataClass.COMPANY_MAIL, validate=_validate_vision
    )
    assert (result.status, result.attempts) == (status, 3)
    assert store.writer.execute("SELECT count(*) FROM ai_run").fetchone()[0] == 3
    store.close()


def test_item_errors_are_recorded_without_sensitive_error(tmp_path: Path) -> None:
    class Broken(GenericFakeChatModel):
        def invoke(self, input: Any, *args: Any, **kwargs: Any) -> AIMessage:
            raise RuntimeError("secret mail or API key")

    store = open_store(tmp_path)
    gw = LlmGateway(MemoryCredentialStore(), tmp_path / "logs", lambda ep, st, key: Broken(messages=iter([])))
    result = gw.invoke(store.writer, "triage", [HumanMessage("data")], DataClass.COMPANY_MAIL)
    assert result.status == "failed" and result.attempts == 3
    rows = store.writer.execute("SELECT error FROM ai_run").fetchall()
    assert [r[0] for r in rows] == ["RuntimeError"] * 3
    store.close()


class _StatusError(Exception):
    def __init__(self, status_code: int) -> None:
        super().__init__("secret")
        self.status_code = status_code


@pytest.mark.parametrize(
    "exc", [ConnectionError("down"), TimeoutError(), _StatusError(500), _StatusError(404)]
)
def test_connection_errors_stop_the_job_instead_of_failing_items(tmp_path: Path, exc: Exception) -> None:
    """Ollama가 꺼져 있을 때 항목을 failed로 굳히면 다시 고르지 않으므로 작업을 멈춰야 한다."""

    class Down(GenericFakeChatModel):
        def invoke(self, input: Any, *args: Any, **kwargs: Any) -> AIMessage:
            raise exc

    store = open_store(tmp_path)
    gw = LlmGateway(MemoryCredentialStore(), tmp_path / "logs", lambda ep, st, key: Down(messages=iter([])))
    with pytest.raises(LlmUnavailable) as caught:
        gw.invoke(store.writer, "triage", [HumanMessage("data")], DataClass.COMPANY_MAIL)
    assert "secret" not in str(caught.value)
    store.close()


def _down(exc: Exception) -> GenericFakeChatModel:
    class Down(GenericFakeChatModel):
        def invoke(self, input: Any, *args: Any, **kwargs: Any) -> AIMessage:
            raise exc

    return Down(messages=iter([]))


@pytest.mark.parametrize("retries", [0, 2, 4])
def test_token_repeat_limit_500_is_item_failure_not_unavailable(tmp_path: Path, retries: int) -> None:
    detail = "prediction aborted, token repeat limit reached: secret mail"
    exc = ResponseError(detail, status_code=500)
    store = open_store(tmp_path)
    try:
        config = default_config_store()
        save_stage(config, replace(load_stage(config, "triage"), retries=retries))
        gw = LlmGateway(MemoryCredentialStore(), tmp_path / "logs", lambda ep, st, key: _down(exc))
        result = gw.invoke(store.writer, "triage", [HumanMessage("secret mail")], DataClass.COMPANY_MAIL)
        assert (result.status, result.attempts, result.text) == ("failed", retries + 1, "")
        rows = store.writer.execute("SELECT status, error, attempt FROM ai_run ORDER BY id").fetchall()
        assert [tuple(row) for row in rows] == [
            ("failed", "ResponseError", attempt) for attempt in range(1, retries + 2)
        ]
    finally:
        store.close()


@pytest.mark.parametrize("code", [500, 502, 503])
def test_other_500_still_unavailable(tmp_path: Path, code: int) -> None:
    store = open_store(tmp_path)
    try:
        gw = LlmGateway(
            MemoryCredentialStore(),
            tmp_path / "logs",
            lambda ep, st, key: _down(ResponseError("internal server error: secret", status_code=code)),
        )
        with pytest.raises(LlmUnavailable):
            gw.invoke(store.writer, "triage", [HumanMessage("data")], DataClass.COMPANY_MAIL)
        rows = store.writer.execute("SELECT status, error, attempt FROM ai_run").fetchall()
        assert [tuple(row) for row in rows] == [("failed", "ResponseError", 1)] * 3
    finally:
        store.close()


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("prediction aborted, token repeat limit reached", True),
        ("Prediction Aborted, TOKEN REPEAT LIMIT Reached (status code: 500)", True),
        ("ToKeN RePeAt LiMiT", True),
        ("internal server error", False),
        ("rate limit reached", False),
        ("maximum context length exceeded", False),
        ("", False),
    ],
)
def test_input_aborted_matches_case_insensitive(message: str, expected: bool) -> None:
    from mailmgr.core.llm.gateway import input_aborted

    assert input_aborted(message) is expected


@pytest.mark.parametrize(
    ("exc", "error"),
    [
        (TimeoutError(), "TimeoutError"),
        (ConnectionError("down"), "ConnectionError"),
        (_StatusError(503), "_StatusError"),
    ],
)
def test_unavailable_call_is_recorded_before_stopping(tmp_path: Path, exc: Exception, error: str) -> None:
    """시간 초과·연결 실패도 실제 호출이므로 실행 기록에 남긴다(오류 내용은 형식 이름만)."""
    sent: list[int] = []

    class Model(GenericFakeChatModel):
        def invoke(self, input: Any, *args: Any, **kwargs: Any) -> AIMessage:
            sent.append(1)
            if len(sent) == 1:
                return AIMessage("")  # 첫 시도는 빈 응답으로 재시도한다
            raise exc

    store = open_store(tmp_path)
    gw = LlmGateway(MemoryCredentialStore(), tmp_path / "logs", lambda ep, st, key: Model(messages=iter([])))
    with pytest.raises(LlmUnavailable):
        gw.invoke(store.writer, "triage", [HumanMessage("data")], DataClass.COMPANY_MAIL)
    rows = store.writer.execute("SELECT status, error, attempt FROM ai_run ORDER BY id").fetchall()
    assert [tuple(r) for r in rows] == [("failed", "InvalidResponse", 1), *[("failed", error, 2)] * 3]
    store.close()


def test_interactive_rate_limit_after_429_is_recorded(tmp_path: Path) -> None:
    store = open_store(tmp_path)
    gw = LlmGateway(
        MemoryCredentialStore(),
        tmp_path / "logs",
        lambda ep, st, key: _down(_StatusError(429)),
        rate_limiter=RateLimiter(),
    )
    with pytest.raises(RateLimited):
        gw.invoke(store.writer, "triage", [HumanMessage("data")], DataClass.COMPANY_MAIL, wait_limit=5)
    row = store.writer.execute("SELECT status, error, params FROM ai_run").fetchone()
    assert (row["status"], row["error"]) == ("failed", "RateLimited")
    assert json.loads(row["params"])["http_429_count"] == 1
    store.close()


def test_rate_limit_without_sending_is_not_recorded(tmp_path: Path) -> None:
    store = open_store(tmp_path)
    gw = LlmGateway(
        MemoryCredentialStore(),
        tmp_path / "logs",
        lambda ep, st, key: _down(AssertionError("보내면 안 된다")),
        rate_limiter=RateLimiter(),
    )
    with pytest.raises(RateLimited):
        gw.invoke(store.writer, "triage", [HumanMessage("data")], DataClass.COMPANY_MAIL, wait_limit=0)
    assert store.writer.execute("SELECT count(*) FROM ai_run").fetchone()[0] == 0
    store.close()


@pytest.mark.parametrize("detached", [True, False])
def test_unavailable_runs_survive_job_rollback(tmp_path: Path, detached: bool) -> None:
    """작업 묶음이 되돌려져도 실패한 호출 기록은 남는다."""
    store = open_store(tmp_path)
    gw = LlmGateway(MemoryCredentialStore(), tmp_path / "logs", lambda ep, st, key: _down(TimeoutError()))

    class Handler:
        kind = "llm"

        def run_batch(self, ctx: BatchContext, cursor: Any | None) -> BatchResult:
            messages = [HumanMessage("data")]
            if detached:
                gw.prepare("triage", messages, DataClass.COMPANY_MAIL).run_detached().save(ctx.conn)
            else:
                gw.invoke(ctx.conn, "triage", messages, DataClass.COMPANY_MAIL)
            raise AssertionError("도달하지 않는다")

    runner = JobRunner(store, {"llm": Handler()})
    assert runner.run(runner.submit("llm")) == JobState.FAILED
    rows = store.writer.execute("SELECT stage, status, error FROM ai_run").fetchall()
    assert [tuple(r) for r in rows] == [("triage", "failed", "TimeoutError")] * 3
    store.close()


def test_unavailable_runs_survive_item_isolation(tmp_path: Path) -> None:
    store = open_store(tmp_path)
    gw = LlmGateway(MemoryCredentialStore(), tmp_path / "logs", lambda ep, st, key: _down(TimeoutError()))

    class Handler:
        kind = "llm"

        def run_batch(self, ctx: BatchContext, cursor: Any | None) -> BatchResult:
            ctx.isolate(
                "llm", "x", lambda: gw.invoke(ctx.conn, "triage", [HumanMessage("d")], DataClass.COMPANY_MAIL)
            )
            return BatchResult(cursor=1, processed=1, done=True)

    runner = JobRunner(store, {"llm": Handler()})
    assert runner.run(runner.submit("llm")) == JobState.DONE
    assert store.writer.execute("SELECT count(*) FROM ai_run").fetchone()[0] == 3
    store.close()


def test_ollama_uses_native_context_thinking_and_body_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("mailmgr.core.llm.gateway._ollama_supports_thinking", lambda url, model: True)
    st = StageConfig("image_text", "ollama", "qwen3-vl:8b-instruct", max_tokens=2048, num_ctx=12345)
    model = default_chat_factory(LOCAL_ENDPOINT, st, None)
    assert isinstance(model, ChatOllama)
    assert model.num_ctx == 12345 and model.num_predict == 2048 and model.reasoning is True
    assert str(model.base_url) == "http://127.0.0.1:11434"
    store = open_store(tmp_path)
    fake = GenericFakeChatModel(
        messages=iter([AIMessage("본문", additional_kwargs={"reasoning_content": "생각"})])
    )
    gw = LlmGateway(MemoryCredentialStore(), tmp_path / "logs", lambda ep, st, key: fake)
    assert gw.invoke(store.writer, "triage", [HumanMessage("data")], DataClass.COMPANY_MAIL).text == "본문"
    store.close()


def test_ollama_omits_think_for_unsupported_model(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("mailmgr.core.llm.gateway._ollama_supports_thinking", lambda url, model: False)
    model = default_chat_factory(
        LOCAL_ENDPOINT, StageConfig("image_text", "ollama", "qwen3-vl:8b-instruct"), None
    )
    assert isinstance(model, ChatOllama) and model.reasoning is None


def test_ollama_capabilities_cached_per_model(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def response(request: Any, **kwargs: Any) -> io.BytesIO:
        model = json.loads(request.data)["model"]
        calls.append(model)
        return io.BytesIO(
            json.dumps({"capabilities": ["thinking"] if model == "text" else ["vision"]}).encode()
        )

    monkeypatch.setattr("mailmgr.core.llm.gateway.urllib.request.urlopen", response)
    _ollama_supports_thinking.cache_clear()
    try:
        assert _ollama_supports_thinking("http://127.0.0.1:11434", "text")
        assert _ollama_supports_thinking("http://127.0.0.1:11434", "text")
        assert not _ollama_supports_thinking("http://127.0.0.1:11434", "vision")
        assert not _ollama_supports_thinking("https://example.com", "text")
        assert calls == ["text", "vision"]
    finally:
        _ollama_supports_thinking.cache_clear()


def test_vision_refusal_retry_then_success(tmp_path: Path) -> None:
    store = open_store(tmp_path)
    model = GenericFakeChatModel(messages=iter([AIMessage("no image"), AIMessage("없음\n설명: 사진")]))
    gw = LlmGateway(MemoryCredentialStore(), tmp_path / "logs", lambda ep, st, key: model)
    result = gw.invoke(
        store.writer, "image_text", [HumanMessage("data")], DataClass.COMPANY_MAIL, validate=_validate_vision
    )
    assert result.status == "done" and result.attempts == 2
    assert isinstance(InvalidResponse("refused", refused=True), ValueError)
    store.close()


def test_retry_instruction_is_used_after_first_validation_failure(tmp_path: Path) -> None:
    seen: list[Any] = []

    class Model(GenericFakeChatModel):
        def invoke(self, input: Any, *args: Any, **kwargs: Any) -> AIMessage:
            seen.append(list(input))
            return AIMessage("" if len(seen) == 1 else "ok")

    store = open_store(tmp_path)
    gw = LlmGateway(MemoryCredentialStore(), tmp_path / "logs", lambda ep, st, key: Model(messages=iter([])))
    save_stage(
        default_config_store(),
        replace(
            load_stage(default_config_store(), "mail_interpretation"), retry_prompt="DB retry instruction"
        ),
    )
    result = gw.invoke(
        store.writer,
        "mail_interpretation",
        [HumanMessage("source")],
        DataClass.COMPANY_MAIL,
        retry_instruction="short JSON only",
    )
    assert result.status == "done" and result.attempts == 2
    assert seen[0][-1] == HumanMessage("source")
    assert seen[1][-1] == HumanMessage("DB retry instruction")
    assert seen[1][:-1] == seen[0]
    store.close()


def test_explore_retry_after_cut_reply_asks_for_a_short_call(tmp_path: Path) -> None:
    # 2026-11-26 v1.2 기준선: 원문 탐색 호출의 7%가 출력 한도(1,024)에서 잘렸다. 한 sh 명령에 메일 경로를
    # 수십 개 나열한 경우였고, 같은 입력으로 다시 보내면 또 잘렸다(실패 299건 중 129건이 두 번째 시도).
    store = open_store(tmp_path)
    seen: list[list[str]] = []
    replies = iter([AIMessage("", response_metadata={"finish_reason": "length"}), AIMessage("ok")])

    class Model(GenericFakeChatModel):
        def invoke(self, input: Any, *args: Any, **kwargs: Any) -> AIMessage:
            seen.append([str(m.content) for m in input])
            return next(replies)

    gw = LlmGateway(MemoryCredentialStore(), tmp_path / "logs", lambda ep, st, key: Model(messages=iter([])))
    result = gw.invoke(store.writer, "qa_explore", [HumanMessage("요청")], DataClass.COMPANY_MAIL)
    assert result.attempts == 2
    retry = seen[1][-1]
    assert "출력 한도" in retry and "경로" in retry
    assert "경로를 여러 개 나열하지" in (load_stage(default_config_store(), "qa_explore").system_prompt or "")
    store.close()
