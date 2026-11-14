"""도구 호출은 가짜 모델로 검증하고 실제 Ollama는 명시적으로 선택한다."""

import json
import os
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from pydantic import Field

from mailmgr.core.config import default_config_store
from mailmgr.core.llm import (
    LLM_MIGRATIONS,
    DataClass,
    LlmGateway,
    MemoryCredentialStore,
    load_stage,
    save_stage,
)
from mailmgr.core.llm.tools import ToolCall, ToolSpec, ToolsUnsupported
from mailmgr.core.store import Store

COUNT = ToolSpec(
    "count_mails",
    "메일 수를 센다",
    {
        "type": "object",
        "properties": {"sender": {"type": "string", "description": "보낸 사람"}},
    },
)


class FakeModel(GenericFakeChatModel):
    replies: list[Any]
    sent: list[list[BaseMessage]] = Field(default_factory=list)
    bound: list[Any] = Field(default_factory=list)
    unsupported: bool = False

    def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
        if self.unsupported:
            raise NotImplementedError("private model details")
        self.bound.extend(tools)
        return self

    def invoke(self, input: Any, *args: Any, **kwargs: Any) -> AIMessage:
        self.sent.append(list(input))
        reply = self.replies[min(len(self.sent) - 1, len(self.replies) - 1)]
        if isinstance(reply, Exception):
            raise reply
        return reply


@pytest.fixture
def runtime(tmp_path: Path):
    store = Store(tmp_path / "data")
    store.migrate(LLM_MIGRATIONS)
    yield store.writer
    store.close()


def gateway(tmp_path: Path, model: FakeModel) -> LlmGateway:
    return LlmGateway(MemoryCredentialStore(), tmp_path / "logs", lambda *_: model)


def call(gw: LlmGateway, conn: Any, messages: Any = None, tools: Any = (COUNT,)):
    return gw.invoke(
        conn,
        "qa_main",
        messages or [HumanMessage("몇 통? private-question")],
        DataClass.COMPANY_MAIL,
        tools=tools,
    )


def test_native_tool_call_returns_tool_calls_and_allows_empty_text(runtime, tmp_path):
    model = FakeModel(
        messages=iter([]),
        replies=[
            AIMessage(
                content="",
                tool_calls=[
                    {"name": "count_mails", "args": {"sender": "kim"}, "id": "c1"},
                ],
            )
        ],
    )
    result = call(gateway(tmp_path, model), runtime)
    assert result.status == "done" and result.text == ""
    assert result.tool_calls == (ToolCall("c1", "count_mails", {"sender": "kim"}),)
    assert model.bound[0]["function"]["parameters"] == COUNT.parameters


def test_input_chars_uses_stage_settings_for_any_endpoint(tmp_path):
    gw = gateway(tmp_path, FakeModel(messages=iter([]), replies=[]))
    assert gw.input_chars("qa_main") == int((32768 - 2048 - 256) / 1.5)


def test_prepare_preserves_multiple_native_calls_with_deadline(runtime, tmp_path):
    model = FakeModel(
        messages=iter([]),
        replies=[
            AIMessage(
                content="조회합니다",
                tool_calls=[
                    {"name": "count_mails", "args": {"sender": "kim"}, "id": "c1"},
                    {"name": "count_mails", "args": {"sender": "lee"}, "id": "c2"},
                ],
            )
        ],
    )
    detached = (
        gateway(tmp_path, model)
        .prepare(
            "qa_main",
            [HumanMessage("두 사람의 메일 수")],
            DataClass.COMPANY_MAIL,
            tools=[COUNT],
            wait_limit=10,
        )
        .run_detached()
    )
    result = detached.save(runtime)
    assert result.status == "done" and result.text == "조회합니다"
    assert result.tool_calls == (
        ToolCall("c1", "count_mails", {"sender": "kim"}),
        ToolCall("c2", "count_mails", {"sender": "lee"}),
    )
    assert result.ai_run_id > 0


def test_native_text_without_calls_reaches_agent_for_correction(runtime, tmp_path):
    model = FakeModel(messages=iter([]), replies=[AIMessage(content="도구 없이 낸 답")])
    result = call(gateway(tmp_path, model), runtime)
    assert result.status == "done" and result.tool_calls == ()
    assert result.text == "도구 없이 낸 답"


@pytest.mark.parametrize("tools", [(COUNT,), None, ()])
def test_reply_without_text_and_tool_calls_is_invalid_and_retried(runtime, tmp_path, tools):
    model = FakeModel(messages=iter([]), replies=[AIMessage(content="")])
    result = call(gateway(tmp_path, model), runtime, tools=tools)
    assert result.status == "failed" and result.attempts == 2
    assert len(model.sent) == 2
    assert runtime.execute("SELECT error FROM ai_run").fetchall()[0][0] == "InvalidResponse"


@pytest.mark.parametrize("mode", ["native", "json"])
def test_unknown_tool_name_is_invalid(runtime, tmp_path, mode):
    save_stage(default_config_store(), replace(load_stage(default_config_store(), "qa_main"), tool_mode=mode))
    reply = (
        AIMessage(content='{"tool":"steal_mail","args":{}}')
        if mode == "json"
        else AIMessage(content="", tool_calls=[{"name": "steal_mail", "args": {}, "id": "bad"}])
    )
    result = call(gateway(tmp_path, FakeModel(messages=iter([]), replies=[reply])), runtime)
    assert result.status == "failed" and result.tool_calls == ()


def json_mode():
    save_stage(
        default_config_store(), replace(load_stage(default_config_store(), "qa_main"), tool_mode="json")
    )


def test_json_mode_parses_single_tool_call(runtime, tmp_path):
    json_mode()
    model = FakeModel(
        messages=iter([]), replies=[AIMessage(content='{"tool":"count_mails","args":{"sender":"kim"}}')]
    )
    seen = []
    gw = LlmGateway(MemoryCredentialStore(), tmp_path / "logs", lambda ep, st, key: seen.append(st) or model)
    result = call(gw, runtime)
    assert result.status == "done" and len(result.tool_calls) == 1
    assert result.tool_calls[0].name == "count_mails" and result.tool_calls[0].args == {"sender": "kim"}
    assert result.tool_calls[0].id
    assert model.bound == [] and seen[0].response_format == "json"
    assert "count_mails" in model.sent[0][0].content and "보낸 사람" in model.sent[0][0].content


@pytest.mark.parametrize("text", ["broken private-answer", "[]", "{}", '{"tool":"count_mails","args":[]}'])
def test_json_mode_invalid_reply_retries_then_fails(runtime, tmp_path, text):
    json_mode()
    model = FakeModel(messages=iter([]), replies=[AIMessage(content=text)])
    result = call(gateway(tmp_path, model), runtime)
    assert result.status == "failed" and result.attempts == 2 and result.tool_calls == ()
    rows = str([tuple(r) for r in runtime.execute("SELECT * FROM ai_run")])
    assert "private-answer" not in rows and "private-question" not in rows


def test_json_mode_converts_tool_history(runtime, tmp_path):
    json_mode()
    model = FakeModel(messages=iter([]), replies=[AIMessage(content='{"tool":"count_mails","args":{}}')])
    history = [
        HumanMessage("조회"),
        AIMessage(content="", tool_calls=[{"name": "count_mails", "args": {}, "id": "c1"}]),
        ToolMessage(content="17통", tool_call_id="c1"),
    ]
    call(gateway(tmp_path, model), runtime, history)
    sent = model.sent[0]
    assert not any(isinstance(m, ToolMessage) for m in sent)
    assert any(
        isinstance(m, HumanMessage) and "도구 결과(count_mails)" in m.content and "17통" in m.content
        for m in sent
    )
    ai = next(m for m in sent if isinstance(m, AIMessage))
    assert json.loads(ai.content) == {"tool": "count_mails", "args": {}} and ai.tool_calls == []


@pytest.mark.parametrize("server_error", [False, True])
def test_tools_unsupported_raises(runtime, tmp_path, server_error):
    error = httpx.HTTPStatusError(
        "private mail contents",
        request=httpx.Request("POST", "http://local"),
        response=httpx.Response(400, json={"error": "model does not support tools"}),
    )
    model = FakeModel(messages=iter([]), replies=[error], unsupported=not server_error)
    with pytest.raises(ToolsUnsupported, match="JSON"):
        call(gateway(tmp_path, model), runtime)
    assert "private mail" not in str([tuple(r) for r in runtime.execute("SELECT * FROM ai_run")])


def test_missing_thought_signature_is_reported_as_tools_unsupported(runtime, tmp_path):
    error = httpx.HTTPStatusError(
        "Error code: 400",
        request=httpx.Request("POST", "http://local"),
        response=httpx.Response(
            400,
            json={
                "error": {"message": "Function call is missing a thought_signature in functionCall parts."}
            },
        ),
    )
    model = FakeModel(messages=iter([]), replies=[error], unsupported=False)
    with pytest.raises(ToolsUnsupported, match="JSON"):
        call(gateway(tmp_path, model), runtime)


def test_calls_without_tools_behave_as_before(runtime, tmp_path):
    model = FakeModel(messages=iter([]), replies=[AIMessage(content="기존 답변")])
    result = call(gateway(tmp_path, model), runtime, tools=None)
    assert result.text == "기존 답변" and result.tool_calls == () and model.bound == []


def test_stage_tool_mode_roundtrip_and_rejects_unknown_value():
    json_mode()
    config = default_config_store()
    assert load_stage(config, "qa_main").tool_mode == "json"
    with pytest.raises(ValueError, match="tool_mode"):
        save_stage(config, replace(load_stage(config, "qa_main"), tool_mode="unknown"))


@pytest.mark.parametrize(
    "name,tokens,timeout",
    [
        ("main", 2048, 60),
        ("evidence", 1024, 45),
        ("reader", 1024, 45),
        ("verify", 1024, 45),
        ("inquiry", 512, 30),
        ("compact", 1024, 45),
    ],
)
def test_default_agent_stages(name, tokens, timeout):
    st = load_stage(default_config_store(), "qa_" + name)
    assert (st.endpoint, st.model, st.num_ctx, st.tool_mode) == ("ollama", "gemma4:e4b", 32768, "native")
    assert (st.max_tokens, st.timeout, st.retries, st.thinking) == (tokens, timeout, 1, False)
    assert st.system_prompt


def local_model_tool_call(runtime, tmp_path, mode):
    save_stage(default_config_store(), replace(load_stage(default_config_store(), "qa_main"), tool_mode=mode))
    gw = LlmGateway(MemoryCredentialStore(), tmp_path / "logs")
    result = call(gw, runtime, [HumanMessage("count_mails 도구를 sender kim으로 호출하세요.")])
    assert result.status == "done" and result.tool_calls[0].name == "count_mails"


@pytest.mark.skipif(os.environ.get("MAILMGR_TEST_LLM") != "1", reason="로컬 LLM 옵트인")
def test_local_model_native_tool_call(runtime, tmp_path):
    local_model_tool_call(runtime, tmp_path, "native")


@pytest.mark.skipif(os.environ.get("MAILMGR_TEST_LLM") != "1", reason="로컬 LLM 옵트인")
def test_local_model_json_tool_call(runtime, tmp_path):
    local_model_tool_call(runtime, tmp_path, "json")
