from __future__ import annotations

import json
import os
import sqlite3
import sys
import urllib.request
import uuid
from collections.abc import Iterator
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage

from mailmgr.core.config import default_config_store
from mailmgr.core.llm import (
    LLM_MIGRATIONS,
    DataClass,
    Endpoint,
    EndpointKind,
    LlmGateway,
    MemoryCredentialStore,
    StageConfig,
    default_chat_factory,
    load_endpoint,
    load_stage,
    save_endpoint,
    save_stage,
)
from mailmgr.core.llm.prompts import prompt_version
from mailmgr.core.store import Store

LOCAL = Endpoint(
    name="ollama",
    kind=EndpointKind.OPENAI,
    base_url="http://127.0.0.1:11434/v1",
    allowed=frozenset({DataClass.PUBLIC, DataClass.COMPANY_MAIL}),
)
EXTERNAL = Endpoint(
    name="claude-public",
    kind=EndpointKind.ANTHROPIC,
    base_url="https://api.anthropic.com",
    allowed=frozenset({DataClass.PUBLIC}),
    credential_name="claude-public",
)


class Recorder:
    """가짜 모델을 만들고, 게이트웨이가 넘긴 설정·키·메시지를 기록한다."""

    def __init__(self, reply: str = "ok") -> None:
        self.reply = reply
        self.calls: list[tuple[Endpoint, StageConfig, str | None]] = []
        self.sent: list[list[BaseMessage]] = []

    def __call__(self, ep: Endpoint, st: StageConfig, api_key: str | None) -> BaseChatModel:
        self.calls.append((ep, st, api_key))
        recorder = self

        class Fake(GenericFakeChatModel):
            def invoke(self, input: Any, *args: Any, **kwargs: Any) -> AIMessage:
                recorder.sent.append(list(input))
                return AIMessage(
                    recorder.reply,
                    usage_metadata={
                        "input_tokens": 11,
                        "output_tokens": 3,
                        "total_tokens": 14,
                        "input_token_details": {"cache_read": 8},
                    },
                )

            async def ainvoke(self, input: Any, *args: Any, **kwargs: Any) -> AIMessage:
                # 연결 시험은 끊을 수 있게 비동기로 부른다.
                return self.invoke(input)

        return Fake(messages=iter([]))


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    store = Store(tmp_path)
    store.migrate(LLM_MIGRATIONS)
    with store.batch():
        save_endpoint(default_config_store(), LOCAL)
        save_endpoint(default_config_store(), EXTERNAL)
        save_stage(
            default_config_store(),
            StageConfig("triage", "ollama", "qwen3:8b", effort="low", system_prompt="분류하라"),
        )
        save_stage(
            default_config_store(), StageConfig("summary_external", "claude-public", "claude-opus-5-5")
        )
    yield store.writer
    store.close()


def test_config_round_trip(conn: sqlite3.Connection) -> None:
    assert load_endpoint(default_config_store(), "ollama") == LOCAL
    assert load_endpoint(default_config_store(), "claude-public") == replace(
        EXTERNAL, allowed=frozenset(DataClass)
    )
    assert "allowed:" not in default_config_store().path("settings.yaml").read_text(encoding="utf-8")
    st = load_stage(default_config_store(), "triage")
    assert (st.endpoint, st.model, st.effort, st.system_prompt) == ("ollama", "qwen3:8b", "low", "분류하라")
    with pytest.raises(KeyError):
        load_stage(default_config_store(), "nope")
    with pytest.raises(ValueError, match="effort"):
        save_stage(default_config_store(), StageConfig("x", "ollama", "m", effort="extreme"))


def test_connection_reply_redacts_secret_before_truncation(tmp_path: Path) -> None:
    secret = "private-key-" * 30
    credentials = MemoryCredentialStore()
    credentials.set("key", secret)
    recorder = Recorder("reply: " + secret)
    gateway = LlmGateway(credentials, tmp_path / "logs", recorder)
    endpoint = replace(LOCAL, credential_name="key")
    ok, _, detail = gateway.test_endpoint(endpoint, "fake")
    assert ok and "private-key" not in detail


@pytest.mark.parametrize(
    ("kind", "base_url"),
    [(EndpointKind.CODEX_EXEC, "codex"), (EndpointKind.GEMINI, None)],
    ids=["codex", "gemini"],
)
def test_company_mail_uses_selected_connection(
    conn: sqlite3.Connection, tmp_path: Path, kind: EndpointKind, base_url: str | None
) -> None:
    endpoint = replace(LOCAL, name=f"selected-{kind.value}", kind=kind)
    if base_url is not None:
        endpoint = replace(endpoint, base_url=base_url)
    save_endpoint(default_config_store(), endpoint)
    save_stage(default_config_store(), StageConfig("selected", endpoint.name, "fake"))
    recorder = Recorder()
    gateway = LlmGateway(MemoryCredentialStore(), tmp_path / "logs", recorder)
    result = gateway.invoke(conn, "selected", [HumanMessage("company mail")], DataClass.COMPANY_MAIL)
    assert result.status == "done" and len(recorder.calls) == 1


def test_invoke_records_ai_run_and_prepends_system_prompt(conn: sqlite3.Connection, tmp_path: Path) -> None:
    rec = Recorder("indexed")
    gw = LlmGateway(MemoryCredentialStore(), tmp_path / "logs", rec)
    result = gw.invoke(conn, "triage", [HumanMessage("메일 본문")], DataClass.COMPANY_MAIL)

    assert result.text == "indexed"
    assert rec.sent[0] == [SystemMessage("분류하라"), HumanMessage("메일 본문")]
    row = conn.execute("SELECT * FROM ai_run WHERE id = ?", (result.ai_run_id,)).fetchone()
    assert (row["stage"], row["endpoint"], row["model"], row["prompt_version"]) == (
        "triage",
        "ollama",
        "qwen3:8b",
        load_stage(default_config_store(), "triage").prompt_version,
    )
    assert json.loads(row["params"]) == {
        "effort": "low",
        "max_tokens": 4096,
        "num_ctx": 8192,
        "resend": 0,
        "thinking": False,
        "waited_seconds": 0.0,
        "http_429_count": 0,
    }
    assert (row["input_tokens"], row["output_tokens"], row["cached_input_tokens"]) == (11, 3, 8)


def test_stage_change_applies_to_next_call(conn: sqlite3.Connection, tmp_path: Path) -> None:
    rec = Recorder()
    gw = LlmGateway(MemoryCredentialStore(), tmp_path / "logs", rec)
    gw.invoke(conn, "triage", [HumanMessage("a")], DataClass.COMPANY_MAIL)
    save_stage(default_config_store(), StageConfig("triage", "ollama", "gemma4:e4b", effort="medium"))
    gw.invoke(conn, "triage", [HumanMessage("b")], DataClass.COMPANY_MAIL)
    assert [c[1].model for c in rec.calls] == ["qwen3:8b", "gemma4:e4b"]


def test_stage_execution_options_round_trip_and_model_edit(conn: sqlite3.Connection) -> None:
    st = StageConfig(
        "synthetic_fast",
        "ollama",
        "old",
        timeout=8,
        retries=0,
        thinking=False,
        response_format="json",
        max_tokens=256,
    )
    save_stage(default_config_store(), st)
    assert load_stage(default_config_store(), st.stage) == replace(
        st, prompt_version=prompt_version(st.system_prompt, st.retry_prompt)
    )
    # 설정 편집은 읽은 단계의 모델만 바꿔도 나머지 실행 정책을 보존한다.
    save_stage(
        default_config_store(),
        replace(load_stage(default_config_store(), st.stage), model="new", effort="low"),
    )
    assert load_stage(default_config_store(), st.stage) == replace(
        st, model="new", effort="low", prompt_version=prompt_version(st.system_prompt, st.retry_prompt)
    )


def test_timeout_and_json_factory_follow_config_without_stage_name(conn: sqlite3.Connection) -> None:
    st = StageConfig(
        "arbitrary_stage", "ollama", "synthetic", timeout=7, retries=0, thinking=False, response_format="json"
    )
    model = default_chat_factory(LOCAL, st, None)
    assert model.reasoning is False and model.format == "json"  # type: ignore[attr-defined]
    assert model.client_kwargs["timeout"] == 7  # type: ignore[attr-defined]
    remote = default_chat_factory(Endpoint("local_api", LOCAL.kind, LOCAL.base_url, LOCAL.allowed), st, None)
    assert remote.request_timeout == 7 and remote.max_retries == 0  # type: ignore[attr-defined]


def test_zero_retry_uses_one_attempt_for_any_stage(conn: sqlite3.Connection, tmp_path: Path) -> None:
    save_stage(default_config_store(), StageConfig("synthetic_fast", "ollama", "fake", retries=0))
    rec = Recorder("")
    result = LlmGateway(MemoryCredentialStore(), tmp_path, rec).invoke(
        conn, "synthetic_fast", [HumanMessage("synthetic")], DataClass.PUBLIC
    )
    assert result.status == "failed" and result.attempts == 1 and len(rec.sent) == 1


def test_execution_migration_keeps_existing_general_stage_defaults(tmp_path: Path) -> None:
    store = Store(tmp_path)
    try:
        store.migrate(LLM_MIGRATIONS[:2])
        conn = store.writer
        store.writer.execute(
            "INSERT INTO llm_endpoint VALUES('ollama','openai','http://127.0.0.1:11434','[\"public\",\"company_mail\"]',NULL)"
        )
        conn.execute("INSERT INTO llm_stage(stage,endpoint,model) VALUES('old','ollama','old')")
        store.migrate(LLM_MIGRATIONS)
        st = StageConfig(**dict(conn.execute("SELECT * FROM llm_stage WHERE stage='old'").fetchone()))
        assert (st.timeout, st.retries, st.thinking, st.response_format) == (600, 2, None, None)
    finally:
        store.close()


@pytest.mark.parametrize(
    "edited",
    [
        None,
        "model",
        "system_prompt",
        "max_tokens",
        "thinking",
        "timeout",
        "retries",
        "response_format",
        "num_ctx",
        "prompt_version",
        "effort",
    ],
)
def test_triage_fast_migration_changes_only_untouched_defaults(tmp_path: Path, edited: str | None) -> None:
    from mailmgr.core.llm.defaults import default_stages

    DEFAULT_SYSTEM_PROMPT = default_stages()["triage"].system_prompt

    store = Store(tmp_path)
    try:
        store.migrate(LLM_MIGRATIONS[:3])
        store.writer.execute(
            "INSERT INTO llm_endpoint VALUES('ollama','openai','http://127.0.0.1:11434','[\"public\",\"company_mail\"]',NULL)"
        )
        old = StageConfig(
            "triage", "ollama", "gemma4:e4b", system_prompt=DEFAULT_SYSTEM_PROMPT, max_tokens=2048
        )
        changes: dict[str, Any] = {
            "model": "custom",
            "system_prompt": "사용자 프롬프트",
            "max_tokens": 512,
            "thinking": True,
            "timeout": 30,
            "retries": 0,
            "response_format": "json",
            "num_ctx": 4096,
            "prompt_version": "custom",
            "effort": "low",
        }
        if edited:
            old = replace(old, **{edited: changes[edited]})
        # 당시 스키마의 행을 만든다. 현재 저장 함수는 최신 스키마를 대상으로 한다.
        historical = asdict(old)
        historical.pop("retry_prompt")
        historical.pop("tool_mode")
        historical.pop("retry_thinking")
        historical.pop("temperature")
        historical.pop("thinking_budget")
        names = ",".join(historical)
        placeholders = ",".join("?" for _ in historical)
        store.writer.execute(
            f"INSERT INTO llm_stage({names}) VALUES({placeholders})", tuple(historical.values())
        )
        store.migrate(LLM_MIGRATIONS)
        expected = old if edited else replace(old, max_tokens=256, thinking=False, response_format="json")
        assert (
            StageConfig(
                **dict(store.writer.execute("SELECT * FROM llm_stage WHERE stage='triage'").fetchone())
            )
            == expected
        )
        assert store.migrate(LLM_MIGRATIONS) == []
    finally:
        store.close()


def test_new_triage_uses_fast_policy_and_preserves_edits(tmp_path: Path) -> None:
    from mailmgr.app.assembly import open_store

    store = open_store(tmp_path)
    try:
        initial = load_stage(default_config_store(), "triage")
        assert (initial.max_tokens, initial.thinking, initial.response_format) == (256, False, "json")
        edited = replace(initial, max_tokens=1024, thinking=True, response_format=None)
        save_stage(default_config_store(), edited)
        pass  # Defaults no longer need database registration.
        assert load_stage(default_config_store(), "triage") == edited
    finally:
        store.close()


def test_default_registration_preserves_edited_execution_policy(tmp_path: Path) -> None:
    from mailmgr.app.assembly import open_store

    store = open_store(tmp_path)
    try:
        initial = load_stage(default_config_store(), "query_rewrite")
        assert (initial.timeout, initial.retries, initial.thinking, initial.response_format) == (
            8,
            0,
            False,
            "json",
        )
        edited = replace(initial, timeout=600, retries=2, thinking=None, response_format=None)
        save_stage(default_config_store(), edited)
        pass  # Defaults no longer need database registration.
        assert load_stage(default_config_store(), "query_rewrite") == edited
    finally:
        store.close()


def test_company_mail_to_external_ignores_legacy_allowed(conn: sqlite3.Connection, tmp_path: Path) -> None:
    # 저장 화면을 거치지 않은 옛 YAML의 빈 허용 목록도 호출에 영향을 주지 않는다.
    default_config_store().update_yaml(
        "settings.yaml",
        lambda doc: next(row for row in doc["llm"]["endpoints"] if row["name"] == "claude-public").update(
            allowed=[]
        ),
    )
    rec = Recorder()
    gw = LlmGateway(MemoryCredentialStore(), tmp_path / "logs", rec)
    result = gw.invoke(conn, "summary_external", [HumanMessage("합성 메일 본문")], DataClass.COMPANY_MAIL)
    assert result.status == "done" and len(rec.calls) == 1
    assert conn.execute("SELECT COUNT(*) FROM ai_run").fetchone()[0] == 1
    assert not (tmp_path / "logs" / "llm-blocked.jsonl").exists()


def test_public_request_to_external_uses_stored_credential(conn: sqlite3.Connection, tmp_path: Path) -> None:
    creds = MemoryCredentialStore()
    creds.set("claude-public", "sk-test")
    rec = Recorder()
    gw = LlmGateway(creds, tmp_path / "logs", rec)
    gw.invoke(conn, "summary_external", [HumanMessage("hello")], DataClass.PUBLIC)
    assert rec.calls[0][2] == "sk-test"
    stored = default_config_store().path("settings.yaml").read_text(encoding="utf-8")
    assert "sk-test" not in stored  # 키 값은 DB에 없다


def test_connection_test_reports_failure_instead_of_raising(tmp_path: Path) -> None:
    def broken(ep: Endpoint, st: StageConfig, api_key: str | None) -> BaseChatModel:
        class Broken(GenericFakeChatModel):
            def invoke(self, input: Any, *args: Any, **kwargs: Any) -> AIMessage:
                raise ConnectionError("refused")

        return Broken(messages=iter([]))

    gw = LlmGateway(MemoryCredentialStore(), tmp_path / "logs", broken)
    ok, _, detail = gw.test_endpoint(LOCAL, "qwen3:8b")
    assert not ok
    assert "refused" in detail


@pytest.mark.parametrize("kind", list(EndpointKind))
def test_connection_paths_use_synthetic_probe_with_fake_provider(tmp_path: Path, kind: EndpointKind) -> None:
    """LLM 연결 수용 기준: 세 연결 경로를 가짜로 시험하고 실제 외부 API·codex exec는 실행하지 않는다."""
    endpoint = Endpoint("synthetic", kind, "https://example.invalid", frozenset({DataClass.PUBLIC}))
    rec = Recorder("ok")
    gateway = LlmGateway(MemoryCredentialStore(), tmp_path / "logs", rec)
    ok, seconds, detail = gateway.test_endpoint(endpoint, "synthetic-model")
    assert ok, detail
    assert seconds >= 0
    assert len(rec.calls) == 1
    assert rec.calls[0][0] == endpoint and rec.calls[0][1].model == "synthetic-model"
    assert len(rec.sent) == 1 and rec.sent[0]


GEMINI = Endpoint(
    "gemini",
    EndpointKind.GEMINI,
    "https://generativelanguage.googleapis.com/v1beta/openai",
    frozenset({DataClass.PUBLIC}),
    credential_name="gemini",
)


@pytest.mark.parametrize(
    "effort,thinking,expected",
    [
        (None, None, None),
        ("low", None, "low"),
        ("medium", None, "medium"),
        ("xhigh", None, "high"),
        ("max", None, "high"),
        # Gemini 3·4는 추론을 끌 수 없어 '생각 끔'은 모든 모델이 받는 가장 낮은 단계로 보낸다.
        (None, False, "low"),
        ("high", False, "low"),
    ],
)
def test_gemini_factory_uses_official_client_with_mapped_settings(
    effort: str | None, thinking: bool | None, expected: str | None
) -> None:
    from langchain_google_genai import ChatGoogleGenerativeAI

    st = StageConfig(
        "s",
        "gemini",
        "gemini-3-flash-preview",
        effort=effort,
        thinking=thinking,
        response_format="json",
        max_tokens=777,
        timeout=12,
    )
    model = default_chat_factory(GEMINI, st, "fake-key")
    assert isinstance(model, ChatGoogleGenerativeAI)
    assert model.google_api_key is not None and model.google_api_key.get_secret_value() == "fake-key"
    message = HumanMessage(
        content=[
            {"type": "text", "text": "Describe"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
        ]
    )
    request = model._prepare_request([message])
    config = request["config"]
    assert request["model"] == "gemini-3-flash-preview"
    assert config.max_output_tokens == 777 and config.response_mime_type == "application/json"
    assert (config.thinking_config.thinking_level.value.lower() if expected else None) == expected
    assert config.temperature is None  # Gemini 3 이상은 클라이언트 기본값을 쓴다
    # 클라이언트 재시도는 끈다(1 = 한 번만 보냄). 시간 제한은 밀리초로 들어간다.
    assert config.http_options.retry_options.attempts == 1 and config.http_options.timeout == 12000
    assert request["contents"][0].parts[1].inline_data.mime_type == "image/png"
    # 저장한 OpenAI 호환 주소는 대화 호출에 쓰지 않는다.
    assert model.base_url is None


def test_gemini_tool_call_round_trip_keeps_signature_and_cached_tokens(
    conn: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """네트워크 없이 Google 응답 변환까지 거쳐 서명이 다음 요청에 돌아가고 캐시 토큰이 남는지 본다."""
    from google.genai import types
    from langchain_core.outputs import ChatResult
    from langchain_google_genai import ChatGoogleGenerativeAI
    from langchain_google_genai.chat_models import _response_to_result

    from mailmgr.core.llm import MemoryCredentialStore
    from mailmgr.core.llm.tools import ToolCall, ToolSpec, history_message

    sent: list[Any] = []

    def fake_generate(self: Any, messages: list[BaseMessage], *args: Any, **kwargs: Any) -> ChatResult:
        sent.append(self._prepare_request(messages, **kwargs))
        call = types.FunctionCall(name="count_mails", args={"sender": "kim"}, id="f1")
        return _response_to_result(
            types.GenerateContentResponse(
                candidates=[
                    types.Candidate(
                        content=types.Content(
                            role="model", parts=[types.Part(function_call=call, thought_signature=b"SIG-1")]
                        ),
                        finish_reason=types.FinishReason.STOP,
                    )
                ],
                usage_metadata=types.GenerateContentResponseUsageMetadata(
                    prompt_token_count=100,
                    candidates_token_count=5,
                    cached_content_token_count=60,
                    total_token_count=105,
                ),
            )
        )

    monkeypatch.setattr(ChatGoogleGenerativeAI, "_generate", fake_generate)
    save_endpoint(default_config_store(), GEMINI)
    save_stage(default_config_store(), StageConfig("gemini_tools", "gemini", "gemini-3-flash-preview"))
    creds = MemoryCredentialStore()
    creds.set("gemini", "synthetic-key")
    gateway = LlmGateway(creds, tmp_path / "logs")
    spec = ToolSpec(
        "count_mails", "메일 수", {"type": "object", "properties": {"sender": {"type": "string"}}}
    )
    first = gateway.invoke(
        conn, "gemini_tools", [HumanMessage("몇 통?")], DataClass.COMPANY_MAIL, tools=[spec]
    )
    assert [(c.name, c.args) for c in first.tool_calls] == [("count_mails", {"sender": "kim"})]
    row = conn.execute(
        "SELECT input_tokens, output_tokens, cached_input_tokens FROM ai_run WHERE id=?", (first.ai_run_id,)
    ).fetchone()
    assert tuple(row) == (100, 5, 60)
    ai = history_message(first.message, [ToolCall("main-1-0", "count_mails", {"sender": "kim"})])
    gateway.invoke(
        conn,
        "gemini_tools",
        [HumanMessage("몇 통?"), ai, ToolMessage("17통", tool_call_id="main-1-0", name="count_mails")],
        DataClass.COMPANY_MAIL,
        tools=[spec],
    )
    model_turn = next(c for c in sent[1]["contents"] if c.role == "model")
    assert [(p.function_call.name, p.thought_signature) for p in model_turn.parts] == [
        ("count_mails", b"SIG-1")
    ]


def test_cli_gemini_test_uses_default_address(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import argparse

    from mailmgr.app import cli

    seen: list[Endpoint] = []

    def fake_test(self: Any, ep: Endpoint, model: str, effort: str | None = None) -> tuple[bool, float, str]:
        seen.append(ep)
        return True, 0.0, "pong"

    monkeypatch.setenv("MAILMGR_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(cli.LlmGateway, "test_endpoint", fake_test)
    args = argparse.Namespace(
        llm_cmd="test",
        kind="gemini",
        base_url=None,
        model="gemini-test",
        credential=None,
        key_env=None,
        effort=None,
    )
    assert cli._llm(args) == 0
    assert seen[0].kind == EndpointKind.GEMINI
    assert seen[0].base_url == "https://generativelanguage.googleapis.com/v1beta/openai"


def test_gemini_upper_case_max_tokens_is_invalid(conn: sqlite3.Connection, tmp_path: Path) -> None:
    class Cut(GenericFakeChatModel):
        def invoke(self, input: Any, *args: Any, **kwargs: Any) -> AIMessage:
            return AIMessage("잘린 답", response_metadata={"finish_reason": "MAX_TOKENS"})

    gateway = LlmGateway(MemoryCredentialStore(), tmp_path / "logs", lambda *_: Cut(messages=iter([])))
    result = gateway.invoke(conn, "triage", [HumanMessage("x")], DataClass.COMPANY_MAIL)
    assert result.status == "failed" and result.cut is True


def test_sdk_length_error_marks_result_cut(conn: sqlite3.Connection, tmp_path: Path) -> None:
    class LengthFinishReasonError(Exception):
        pass

    class Cut(GenericFakeChatModel):
        def invoke(self, input: Any, *args: Any, **kwargs: Any) -> AIMessage:
            raise LengthFinishReasonError()

    gateway = LlmGateway(MemoryCredentialStore(), tmp_path / "logs", lambda *_: Cut(messages=iter([])))
    result = gateway.invoke(conn, "triage", [HumanMessage("x")], DataClass.COMPANY_MAIL)
    assert result.status == "failed" and result.cut is True
    error = conn.execute("SELECT error FROM ai_run ORDER BY id DESC").fetchone()[0]
    assert error == "LengthFinishReasonError"


def test_http_status_reads_google_error_code_and_cause() -> None:
    from mailmgr.core.llm.rate_limit import http_status

    class GoogleError(Exception):
        code = 429

    class Wrapped(Exception):
        pass

    try:
        try:
            raise GoogleError()
        except GoogleError as exc:
            raise Wrapped("rate") from exc
    except Wrapped as wrapped:
        assert http_status(wrapped) == 429
    assert http_status(ValueError("x")) is None


def test_gemini_model_listing_uses_authenticated_openai_api(monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx
    import openai

    from mailmgr.core.llm.gateway import default_model_lister

    original = openai.OpenAI

    def respond(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://generativelanguage.googleapis.com/v1beta/openai/models"
        assert request.headers["authorization"] == "Bearer synthetic-key"
        return httpx.Response(
            200,
            json={
                "object": "list",
                "data": [
                    {"id": "gemini-b", "object": "model", "created": 0, "owned_by": "google"},
                    {"id": "gemini-a", "object": "model", "created": 0, "owned_by": "google"},
                ],
            },
        )

    with httpx.Client(transport=httpx.MockTransport(respond)) as http_client:
        monkeypatch.setattr(openai, "OpenAI", lambda **kwargs: original(**kwargs, http_client=http_client))
        endpoint = Endpoint(
            "gemini",
            EndpointKind.GEMINI,
            "https://generativelanguage.googleapis.com/v1beta/openai",
            frozenset({DataClass.PUBLIC}),
        )
        assert default_model_lister(endpoint, "synthetic-key") == ["gemini-a", "gemini-b"]


def test_openai_factory_passes_base_url_and_effort() -> None:
    st = StageConfig("triage", "ollama", "qwen3:8b", effort="low", max_tokens=512)
    model = default_chat_factory(Endpoint("llamacpp", LOCAL.kind, LOCAL.base_url, LOCAL.allowed), st, None)
    payload = model._get_request_payload([HumanMessage("hi")])  # type: ignore[attr-defined]
    assert payload["model"] == "qwen3:8b"
    assert payload["reasoning_effort"] == "low"
    assert str(model.openai_api_base) == "http://127.0.0.1:11434/v1"  # type: ignore[attr-defined]


def test_openai_compatible_thinking_off_uses_chat_template_kwargs() -> None:
    st = StageConfig("qa_main", "nvidia", "nvidia/nemotron-test", thinking=False, max_tokens=512)
    nvidia = Endpoint("nvidia", EndpointKind.OPENAI, "https://integrate.api.nvidia.com/v1")
    model = default_chat_factory(nvidia, st, "k")
    assert model.extra_body == {"chat_template_kwargs": {"enable_thinking": False}}  # type: ignore[attr-defined]
    # OpenAI 공식 주소는 이 인자를 받지 않는다. 생각 설정이 없으면 보내지 않는다.
    official = Endpoint("openai", EndpointKind.OPENAI, "https://api.openai.com/v1")
    assert default_chat_factory(official, st, "k").extra_body is None  # type: ignore[attr-defined]
    unset = replace(st, thinking=None)
    assert default_chat_factory(nvidia, unset, "k").extra_body is None  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    ("thinking", "expected"),
    [
        (True, {"enable_thinking": True, "reasoning_budget": 3072}),
        (None, {"reasoning_budget": 3072}),
        (False, {"enable_thinking": False}),
    ],
)
def test_openai_compatible_thinking_budget(thinking: bool | None, expected: dict[str, Any]) -> None:
    st = StageConfig("thread_card", "nvidia", "nemotron", thinking=thinking, thinking_budget=3072)
    nvidia = Endpoint("nvidia", EndpointKind.OPENAI, "https://integrate.api.nvidia.com/v1")
    assert default_chat_factory(nvidia, st, "k").extra_body == {"chat_template_kwargs": expected}  # type: ignore[attr-defined]
    official = Endpoint("openai", EndpointKind.OPENAI, "https://api.openai.com/v1")
    assert default_chat_factory(official, st, "k").extra_body is None  # type: ignore[attr-defined]


def test_anthropic_factory_sends_effort_without_temperature() -> None:
    st = StageConfig("s", "claude-public", "claude-opus-5-5", effort="high", max_tokens=1024)
    model = default_chat_factory(EXTERNAL, st, "sk-test")
    payload = model._get_request_payload([HumanMessage("hi")])  # type: ignore[attr-defined]
    assert payload["model"] == "claude-opus-5-5"
    assert payload["output_config"]["effort"] == "high"
    assert payload["max_tokens"] == 1024
    assert "temperature" not in payload


@pytest.mark.skipif(sys.platform != "win32", reason="Windows 자격 증명 관리자")
def test_windows_credential_store_round_trip() -> None:
    from mailmgr.core.llm import WindowsCredentialStore

    store = WindowsCredentialStore()
    name = f"pytest-{uuid.uuid4().hex}"
    try:
        assert store.get(name) is None
        store.set(name, "sk-테스트-123")
        assert store.get(name) == "sk-테스트-123"
    finally:
        store.delete(name)
    assert store.get(name) is None
    store.delete(name)  # 없는 이름을 지워도 오류가 아니다


def _ollama_model() -> str | None:
    if os.environ.get("MAILMGR_TEST_LLM") != "1":
        return None
    model = os.environ.get("MAILMGR_TEST_OLLAMA_MODEL", "qwen3:8b")
    try:
        with urllib.request.urlopen("http://127.0.0.1:11434/api/tags", timeout=1) as resp:
            names = {m["name"] for m in json.load(resp)["models"]}
    except OSError:
        return None
    return model if model in names else None


@pytest.mark.skipif(_ollama_model() is None, reason="로컬 Ollama 또는 시험 모델이 없다")
def test_ollama_connection(tmp_path: Path) -> None:
    model = _ollama_model()
    assert model is not None
    gw = LlmGateway(MemoryCredentialStore(), tmp_path / "logs")
    ok, seconds, detail = gw.test_endpoint(LOCAL, model)
    assert ok, detail
    assert seconds > 0


def test_env_credential_store_reads_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    from mailmgr.core.llm import EnvCredentialStore

    monkeypatch.setenv("MAILMGR_TEST_KEY", " sk-env ")
    monkeypatch.delenv("MAILMGR_MISSING_KEY", raising=False)
    store = EnvCredentialStore()
    assert store.get("MAILMGR_TEST_KEY") == "sk-env"
    assert store.get("MAILMGR_MISSING_KEY") is None


def test_codex_command_is_sandboxed(tmp_path: Path) -> None:
    from mailmgr.core.llm.codex import build_command, render_prompt

    cmd = build_command("codex", "gpt-5.6-luna", "max", tmp_path / "w", tmp_path / "o.txt")
    assert cmd == [
        "codex",
        "exec",
        "--model",
        "gpt-5.6-luna",
        "--sandbox",
        "read-only",
        "--cd",
        str(tmp_path / "w"),
        "--skip-git-repo-check",
        "--ephemeral",
        "--ignore-user-config",
        "--ignore-rules",
        "--color",
        "never",
        "--json",
        "--config",
        'model_reasoning_effort="xhigh"',
        "--config",
        'instructions="Answer the supplied messages directly. Do not use tools."',
        "--disable",
        "shell_tool",
        "--disable",
        "view_image",
        "--disable",
        "multi_agent",
        "--disable",
        "apps",
        "--disable",
        "image_generation",
        "--disable",
        "sleep_tool",
        "--config",
        "web_search=disabled",
        "--config",
        "project_doc_max_bytes=0",
        "--config",
        "skills.include_instructions=false",
        "--config",
        "include_collaboration_mode_instructions=false",
        "--config",
        "include_apps_instructions=false",
        "--output-last-message",
        str(tmp_path / "o.txt"),
        "-",
    ]
    joined = " ".join(cmd)
    for flag in ("--sandbox read-only", "--ephemeral", "--ignore-user-config", "--ignore-rules"):
        assert flag in joined
    assert "dangerously" not in joined
    assert 'model_reasoning_effort="xhigh"' in cmd  # max는 xhigh로
    assert cmd[-1] == "-"  # 프롬프트는 표준 입력으로
    prompt = render_prompt([SystemMessage("규칙"), HumanMessage("질문")])
    assert "<system>\n규칙\n</system>" in prompt
    assert "<user>\n질문\n</user>" in prompt


def test_codex_factory_and_kind_round_trip(conn: sqlite3.Connection) -> None:
    from mailmgr.core.llm.codex import ChatCodexExec

    ep = Endpoint("codex", EndpointKind.CODEX_EXEC, "codex", frozenset({DataClass.PUBLIC}))
    save_endpoint(default_config_store(), ep)
    assert load_endpoint(default_config_store(), "codex") == replace(ep, allowed=frozenset(DataClass))
    model = default_chat_factory(ep, StageConfig("s", "codex", "gpt-5.6-luna", effort="low"), None)
    assert isinstance(model, ChatCodexExec)
    assert (model.executable, model.model, model.effort) == ("codex", "gpt-5.6-luna", "low")


def test_codex_rejects_unsafe_model_name(tmp_path: Path) -> None:
    from mailmgr.core.llm.codex import build_command

    with pytest.raises(ValueError, match="모델 이름"):
        build_command("codex", "gpt & calc", None, tmp_path, tmp_path / "o.txt")
