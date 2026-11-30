"""메인 모델의 생각 글을 스트리밍으로 흘린다(질문 탭 채팅 UI 설계 "생각 흘리기")."""

import json

import pytest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage

from mailmgr.core.llm.config import Endpoint, EndpointKind, StageConfig
from mailmgr.core.llm.gateway import LlmCall
from mailmgr.core.llm.rate_limit import RateLimiter
from mailmgr.core.llm.tools import ToolSpec

SUBMIT = ToolSpec("submit_answer", "submit", {"type": "object", "properties": {"answer": {"type": "string"}}})
OLLAMA = Endpoint("ollama", EndpointKind.OPENAI, "http://127.0.0.1:11434/v1")
REMOTE = Endpoint("fake", EndpointKind.OPENAI, "http://fake/v1")
SUBMITTED = AIMessage(content="", tool_calls=[dict(id="c", name="submit_answer", args={"answer": "합성 답"})])


def thinking_call(model, endpoint, *, deltas=None, thoughts=None):
    return LlmCall(
        "qa_main",
        StageConfig(stage="qa_main", endpoint=endpoint.name, model="fake", timeout=2, retries=0),
        endpoint,
        lambda *_: model,
        [HumanMessage("synthetic")],
        None,
        None,
        None,
        RateLimiter(),
        ("test", endpoint.name),
        1.0,
        [SUBMIT],
        on_delta=deltas.append if deltas is not None else None,
        on_thinking=thoughts.append if thoughts is not None else None,
    )


class OllamaThinking(GenericFakeChatModel):
    """ChatOllama처럼 생각은 reasoning_content 조각으로, 도구 호출은 마지막 조각에 한 번에 준다."""

    reasoning: bool | None = True

    def bind_tools(self, *a, **kw):
        return self

    def stream(self, *a, **kw):
        yield AIMessageChunk(content="", additional_kwargs={"reasoning_content": "먼저 "})
        yield AIMessageChunk(content="", additional_kwargs={"reasoning_content": "메일을 찾자"})
        yield AIMessageChunk(
            content="",
            tool_calls=[dict(id="c", name="submit_answer", args={"answer": "합성 답"})],
            usage_metadata={"input_tokens": 3, "output_tokens": 2, "total_tokens": 5},
            response_metadata={"done_reason": "stop"},
        )

    def invoke(self, *a, **kw):
        return SUBMITTED


def test_local_ollama_streams_thinking_only_when_reasoning_on():
    deltas, thoughts, records = [], [], []
    result = thinking_call(OllamaThinking(messages=iter([])), OLLAMA, deltas=deltas, thoughts=thoughts).run(
        lambda row: records.append(row) or 1
    )
    assert thoughts == ["먼저 ", "메일을 찾자"]
    # 로컬 Ollama 표준 도구는 초안 조각을 흘리지 않는다(기존 동작).
    assert deltas == []
    assert result.status == "done" and result.tool_calls[0].args["answer"] == "합성 답"
    assert records[0][7:9] == (3, 2)


@pytest.mark.parametrize("reasoning", [False, None])
def test_local_ollama_without_reasoning_keeps_invoke_path(reasoning):
    class Model(OllamaThinking):
        def stream(self, *a, **kw):
            pytest.fail("stream must not run")

    thoughts = []
    model = Model(messages=iter([]), reasoning=reasoning)
    result = thinking_call(model, OLLAMA, deltas=[], thoughts=thoughts).run(lambda _: 1)
    assert thoughts == [] and result.tool_calls[0].args["answer"] == "합성 답"


def test_no_thinking_callback_keeps_ollama_invoke_path():
    class Model(OllamaThinking):
        def stream(self, *a, **kw):
            pytest.fail("stream must not run")

    result = thinking_call(Model(messages=iter([])), OLLAMA, deltas=[]).run(lambda _: 1)
    assert result.tool_calls[0].args["answer"] == "합성 답"


def test_anthropic_thinking_blocks_stream():
    class Model(GenericFakeChatModel):
        def bind_tools(self, *a, **kw):
            return self

        def stream(self, *a, **kw):
            yield AIMessageChunk(content=[{"type": "thinking", "thinking": "근거를 ", "index": 0}])
            yield AIMessageChunk(content=[{"type": "thinking", "thinking": "확인", "index": 0}])
            yield AIMessageChunk(
                content="",
                tool_call_chunks=[dict(name="submit_answer", args='{"answer":"답"}', id="c", index=1)],
            )

    deltas, thoughts = [], []
    ep = Endpoint("claude", EndpointKind.ANTHROPIC, "http://fake")
    result = thinking_call(Model(messages=iter([])), ep, deltas=deltas, thoughts=thoughts).run(lambda _: 1)
    assert thoughts == ["근거를 ", "확인"]
    assert "".join(deltas) == result.tool_calls[0].args["answer"] == "답"


@pytest.mark.parametrize("field", ["reasoning_content", "reasoning"])
def test_openai_compatible_reasoning_delta(monkeypatch, field):
    import httpx2
    from langchain_openai.chat_models.base import _convert_message_to_dict

    from mailmgr.core.llm.gateway import default_chat_factory

    def chunk(delta, finish=None):
        return dict(
            id="r",
            object="chat.completion.chunk",
            model="fake",
            choices=[dict(index=0, delta=delta, finish_reason=finish)],
        )

    events = [
        chunk({"role": "assistant", "content": None, field: "메일 두 통을 "}),
        chunk({field: "비교한다"}),
        chunk(
            dict(
                tool_calls=[
                    dict(
                        index=0,
                        id="c",
                        type="function",
                        function=dict(name="submit_answer", arguments='{"answer":"합성"}'),
                    )
                ]
            )
        ),
        chunk({}, "tool_calls"),
        dict(
            id="r",
            object="chat.completion.chunk",
            model="fake",
            choices=[],
            usage=dict(prompt_tokens=4, completion_tokens=3, total_tokens=7),
        ),
    ]
    wire = "".join("data: " + json.dumps(e, ensure_ascii=False) + "\n\n" for e in events) + "data: [DONE]\n\n"

    def handle(self, request):
        assert json.loads(request.content)["stream"] is True
        return httpx2.Response(
            200, headers={"content-type": "text/event-stream"}, content=wire.encode(), request=request
        )

    monkeypatch.setattr(httpx2.HTTPTransport, "handle_request", handle)
    model = default_chat_factory(REMOTE, StageConfig(stage="qa_main", endpoint="fake", model="fake"), "k")
    deltas, thoughts = [], []
    result = thinking_call(model, REMOTE, deltas=deltas, thoughts=thoughts).run(lambda _: 1)
    assert thoughts == ["메일 두 통을 ", "비교한다"]
    assert "".join(deltas) == result.tool_calls[0].args["answer"] == "합성"
    # 생각 글은 다음 요청 이력으로 다시 보내지 않는다.
    assert result.message is not None
    assert "비교한다" not in json.dumps(_convert_message_to_dict(result.message), ensure_ascii=False)
