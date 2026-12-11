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
    LlmGateway,
    MemoryCredentialStore,
    load_stage,
    save_stage,
)
from mailmgr.core.llm.tools import (
    ToolCall,
    ToolSpec,
    ToolsUnsupported,
    history_message,
    parse_json_call,
    without_args,
)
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
    return LlmGateway(MemoryCredentialStore(), lambda *_: model)


def call(gw: LlmGateway, conn: Any, messages: Any = None, tools: Any = (COUNT,)):
    return gw.invoke(
        conn,
        "qa_main",
        messages or [HumanMessage("몇 통? private-question")],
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
    # 이력에 넣을 원본 응답을 함께 돌려준다(공급사 값 보존).
    assert result.message is model.replies[0]


def test_native_result_keeps_provider_message_and_json_mode_does_not(runtime, tmp_path):
    signed = AIMessage(
        content="",
        tool_calls=[{"name": "count_mails", "args": {}, "id": "g1"}],
        additional_kwargs={SIGNATURES: {"g1": "c2lnbg=="}},
    )
    result = call(gateway(tmp_path, FakeModel(messages=iter([]), replies=[signed])), runtime)
    assert result.message is not None and result.message.additional_kwargs == signed.additional_kwargs
    plain = call(gateway(tmp_path, FakeModel(messages=iter([]), replies=[AIMessage(content="글")])), runtime)
    assert plain.message is None
    json_mode()
    reply = AIMessage(content='{"tool":"count_mails","args":{}}')
    assert call(gateway(tmp_path, FakeModel(messages=iter([]), replies=[reply])), runtime).message is None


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
    gw = LlmGateway(MemoryCredentialStore(), lambda ep, st, key: seen.append(st) or model)
    result = call(gw, runtime)
    assert result.status == "done" and len(result.tool_calls) == 1
    assert result.tool_calls[0].name == "count_mails" and result.tool_calls[0].args == {"sender": "kim"}
    assert result.tool_calls[0].id
    assert model.bound == [] and seen[0].response_format == "json"
    assert "count_mails" in model.sent[0][0].content and "보낸 사람" in model.sent[0][0].content


@pytest.mark.parametrize(
    "text",
    [
        "broken private-answer",
        "[]",
        "{}",
        '{"tool":"count_mails","args":[]}',
        '{"tool":"count_mails","args":{},"sender":"kim"}',
        '[{"tool":"count_mails","args":{}}]',
        'private-answer {"tool": 3}',
    ],
)
def test_json_mode_invalid_reply_retries_then_fails(runtime, tmp_path, text):
    json_mode()
    model = FakeModel(messages=iter([]), replies=[AIMessage(content=text)])
    result = call(gateway(tmp_path, model), runtime)
    assert result.status == "failed" and result.attempts == 2 and result.tool_calls == ()
    rows = str([tuple(r) for r in runtime.execute("SELECT * FROM ai_run")])
    assert "private-answer" not in rows and "private-question" not in rows


@pytest.mark.parametrize(
    "text",
    [
        '{"tool":"count_mails","sender":"kim"}',  # args 감싸기 빠뜨림(2026-11-15 Gemini 수동 시험)
        '施{"tool":"count_mails","args":{"sender":"kim"}}',  # JSON 앞의 엉뚱한 글자
        '```json\n{"tool":"count_mails","args":{"sender":"kim"}}\n```',
    ],
)
def test_json_mode_accepts_missing_args_wrapper_and_stray_characters(runtime, tmp_path, text):
    json_mode()
    model = FakeModel(messages=iter([]), replies=[AIMessage(content=text)])
    result = call(gateway(tmp_path, model), runtime)
    assert result.status == "done" and result.attempts == 1
    assert [(c.name, c.args) for c in result.tool_calls] == [("count_mails", {"sender": "kim"})]


def test_json_leniency_keeps_argument_names_as_written():
    # 잘못된 인자 이름은 별칭으로 고치지 않는다. 도구 실행 쪽 검사가 거부한다.
    (only,) = parse_json_call('{"tool":"explore","mailid":172,"task":"읽기"}')
    assert only.args == {"mailid": 172, "task": "읽기"}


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


def test_missing_thought_signature_is_not_reported_as_tools_unsupported(runtime, tmp_path):
    """서명 누락은 JSON 방식으로 돌릴 일이 아니라 연결 계층이 원본을 보존해야 하는 문제다."""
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
    result = call(gateway(tmp_path, model), runtime)
    assert result.status == "failed" and result.tool_calls == ()


SIGNATURES = "__gemini_function_call_thought_signatures__"


def test_history_message_copies_original_and_renames_provider_ids():
    original = AIMessage(
        content=[
            {"type": "text", "text": "조회합니다"},
            {"type": "tool_use", "id": "a", "name": "count_mails", "input": {"sender": "kim"}},
            {"type": "tool_use", "id": "b", "name": "count_mails", "input": {"sender": "lee"}},
            {"type": "function_call_signature", "signature": "c2ln", "index": 1},
        ],
        tool_calls=[
            {"name": "count_mails", "args": {"sender": "kim"}, "id": "a"},
            {"name": "count_mails", "args": {"sender": "lee"}, "id": "b"},
        ],
        additional_kwargs={SIGNATURES: {"a": "c2lnbg==", "b": "b3RoZXI="}, "other": {"x": 1}},
        response_metadata={"model_provider": "google_genai"},
    )
    copied = history_message(original, [ToolCall("main-1-0", "count_mails", {"sender": "kim"})])
    assert copied.tool_calls == [
        {"name": "count_mails", "args": {"sender": "kim"}, "id": "main-1-0", "type": "tool_call"}
    ]
    assert copied.additional_kwargs == {SIGNATURES: {"main-1-0": "c2lnbg=="}, "other": {"x": 1}}
    assert copied.response_metadata == original.response_metadata
    assert copied.content == [
        {"type": "text", "text": "조회합니다"},
        {"type": "tool_use", "id": "main-1-0", "name": "count_mails", "input": {"sender": "kim"}},
    ]
    # 원본은 바꾸지 않는다.
    assert original.tool_calls[0]["id"] == "a" and SIGNATURES in original.additional_kwargs


def test_history_message_rebuilds_without_matching_original():
    calls = [ToolCall("text-0", "count_mails", {})]
    for original in (None, AIMessage(content="count_mails()")):
        rebuilt = history_message(original, calls)
        assert rebuilt.content == "" and rebuilt.additional_kwargs == {}
        assert [c["id"] for c in rebuilt.tool_calls] == ["text-0"]


def test_without_args_keeps_provider_values():
    message = AIMessage(
        content=[{"type": "text", "text": "긴 설명"}, {"type": "thinking", "thinking": "", "signature": "s"}],
        tool_calls=[{"name": "count_mails", "args": {"sender": "kim"}, "id": "c1"}],
        additional_kwargs={SIGNATURES: {"c1": "c2lnbg=="}},
    )
    trimmed = without_args(message, drop_text=True)
    assert trimmed.tool_calls[0]["args"] == {} and trimmed.tool_calls[0]["id"] == "c1"
    assert trimmed.content == [{"type": "thinking", "thinking": "", "signature": "s"}]
    assert trimmed.additional_kwargs == message.additional_kwargs
    assert without_args(message).content == message.content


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
        ("semantic_search", 4096, 45),
        ("explore", 2048, 45),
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
    gw = LlmGateway(MemoryCredentialStore())
    result = call(gw, runtime, [HumanMessage("count_mails 도구를 sender kim으로 호출하세요.")])
    assert result.status == "done" and result.tool_calls[0].name == "count_mails"


@pytest.mark.skipif(os.environ.get("MAILMGR_TEST_LLM") != "1", reason="로컬 LLM 옵트인")
def test_local_model_native_tool_call(runtime, tmp_path):
    local_model_tool_call(runtime, tmp_path, "native")


@pytest.mark.skipif(os.environ.get("MAILMGR_TEST_LLM") != "1", reason="로컬 LLM 옵트인")
def test_local_model_json_tool_call(runtime, tmp_path):
    local_model_tool_call(runtime, tmp_path, "json")


def rejecting(gw: LlmGateway, tools: Any = (COUNT,)):
    detached = gw.prepare("qa_main", [HumanMessage("몇 통?")], tools=tools, reject_calls=True).run_detached()
    assert detached.error is None
    return detached.result


@pytest.mark.parametrize("mode", ["native", "json"])
def test_reject_calls_returns_unknown_tool_reason_without_retry(tmp_path, mode):
    save_stage(default_config_store(), replace(load_stage(default_config_store(), "qa_main"), tool_mode=mode))
    reply = (
        AIMessage(content='{"tool":"steal_mail","args":{}}')
        if mode == "json"
        else AIMessage(content="", tool_calls=[{"name": "steal_mail", "args": {}, "id": "bad"}])
    )
    model = FakeModel(messages=iter([]), replies=[reply])
    result = rejecting(gateway(tmp_path, model))
    assert len(model.sent) == 1
    assert result.status == "done" and result.tool_calls == () and result.message is None
    assert result.rejected == ("steal_mail: 없는 도구입니다. 쓸 수 있는 도구: count_mails",)


def test_reject_calls_reports_broken_native_arguments_without_values(tmp_path):
    reply = AIMessage(
        content="",
        invalid_tool_calls=[
            {"name": "count_mails", "args": '{"sender": "private-value"', "id": "c1", "error": "bad json"}
        ],
    )
    model = FakeModel(messages=iter([]), replies=[reply])
    result = rejecting(gateway(tmp_path, model))
    assert len(model.sent) == 1 and result.tool_calls == ()
    assert result.rejected == ("count_mails: 인자가 JSON 객체 형식이 아닙니다",)
    assert "private-value" not in "".join(result.rejected)


def test_reject_calls_reports_broken_json_mode_call(tmp_path):
    json_mode()
    model = FakeModel(messages=iter([]), replies=[AIMessage(content="private-answer {")])
    result = rejecting(gateway(tmp_path, model))
    assert len(model.sent) == 1 and result.tool_calls == ()
    assert result.rejected == ('도구 호출 형식이 잘못되었습니다. 형식: {"tool":"이름","args":{…}}',)


def test_reject_calls_keeps_valid_calls_and_text_replies(tmp_path):
    valid = AIMessage(content="", tool_calls=[{"name": "count_mails", "args": {"sender": "kim"}, "id": "c1"}])
    result = rejecting(gateway(tmp_path, FakeModel(messages=iter([]), replies=[valid])))
    assert result.rejected == () and [c.name for c in result.tool_calls] == ["count_mails"]
    text = rejecting(gateway(tmp_path, FakeModel(messages=iter([]), replies=[AIMessage(content="글 답")])))
    assert text.rejected == () and text.text == "글 답"
