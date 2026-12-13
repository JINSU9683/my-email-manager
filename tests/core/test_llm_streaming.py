import json

import pytest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage

from mailmgr.core.llm.config import Endpoint, EndpointKind, StageConfig
from mailmgr.core.llm.gateway import LlmCall
from mailmgr.core.llm.rate_limit import RateLimiter
from mailmgr.core.llm.streaming import AnswerDelta
from mailmgr.core.llm.tools import ToolSpec


@pytest.mark.parametrize("wrapped", [False, True])
def test_incremental_answer_escape_boundaries(wrapped):
    answer = 'line\n"quoted"\\ 한글 😀'
    args = {"not_found": ["answer: not this"], "answer": answer}
    raw = json.dumps({"tool": "submit_answer", "args": args} if wrapped else args, ensure_ascii=True)
    for size in (1, 2, 3, 7, 1000):
        parser = AnswerDelta(wrapped=wrapped)
        chunks = [parser.feed(raw[i : i + size]) for i in range(0, len(raw), size)]
        assert "".join(chunks) == answer
        if size == 1:
            assert sum(bool(c) for c in chunks) > 3


def test_only_answer_string_in_submission():
    parser = AnswerDelta(wrapped=True)
    assert parser.feed('{"tool":"other","args":{"answer":"secret"}}') == ""
    parser = AnswerDelta()
    assert parser.feed('{"other":"\\"answer\\":\\"secret\\"", "answer":"yes"}') == "yes"


SUBMIT = ToolSpec("submit_answer", "submit", {"type": "object", "properties": {"answer": {"type": "string"}}})


class StreamModel(GenericFakeChatModel):
    def bind_tools(self, *a, **kw):
        return self

    def stream(self, *a, **kw):
        yield AIMessageChunk(
            content="", tool_call_chunks=[dict(name="submit_answer", args='{"answer":"a\\', id="c", index=0)]
        )
        yield AIMessageChunk(content="", tool_call_chunks=[dict(name=None, args='n한글"}', id=None, index=0)])
        yield AIMessageChunk(
            content="",
            usage_metadata={"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
            response_metadata={"finish_reason": "tool_calls"},
        )


def test_gateway_stream_reassembles_tools_and_usage():
    deltas, records = [], []
    model = StreamModel(messages=iter([]))
    call = LlmCall(
        "qa_main",
        StageConfig(stage="qa_main", endpoint="fake", model="fake"),
        Endpoint("fake", EndpointKind.OPENAI, "http://fake/v1"),
        lambda *_: model,
        [HumanMessage("synthetic")],
        None,
        None,
        None,
        RateLimiter(),
        ("test", "fake"),
        None,
        [SUBMIT],
        on_delta=deltas.append,
    )
    result = call.run(lambda row: records.append(row) or 1)
    assert "".join(deltas) == result.tool_calls[0].args["answer"] == "a\n한글"
    assert len([d for d in deltas if d]) == 2
    assert records[0][7:9] == (10, 5)
    assert result.message is not None and result.status == "done"


def stream_call(
    model, *, endpoint=None, deltas=None, bodies=None, tools=None, json_mode=False, retries=0, limiter=None
):
    ep = endpoint or Endpoint("fake", EndpointKind.OPENAI, "http://fake/v1")
    return LlmCall(
        "qa_main",
        StageConfig(
            stage="qa_main",
            endpoint=ep.name,
            model="fake",
            timeout=2,
            retries=retries,
            tool_mode="json" if json_mode else "native",
        ),
        ep,
        lambda *_: model,
        [HumanMessage("synthetic")],
        None,
        None,
        None,
        limiter or RateLimiter(),
        ("test", ep.name),
        None if limiter else 1.0,
        tools or [SUBMIT],
        on_body_delta=bodies.append if bodies is not None else None,
        on_delta=deltas.append if deltas is not None else None,
    )


@pytest.mark.parametrize("kind", [EndpointKind.OPENAI, EndpointKind.ANTHROPIC])
def test_real_provider_sse_transport(monkeypatch, tmp_path, kind):
    import httpx

    from mailmgr.core.llm.gateway import default_chat_factory

    parts = ['{"answer":"start\\', 'n\\"quoted\\" \\uD83D', '\\uDE00"}']
    answer = 'start\n"quoted" 😀'
    deltas, records, requests = [], [], []
    if kind == EndpointKind.OPENAI:
        events = [
            dict(
                id="r",
                object="chat.completion.chunk",
                model="fake",
                choices=[
                    dict(
                        index=0,
                        delta=dict(
                            tool_calls=[
                                dict(
                                    index=0,
                                    id="c",
                                    type="function",
                                    function=dict(name="submit_answer", arguments=parts[0]),
                                )
                            ]
                        ),
                        finish_reason=None,
                    )
                ],
            )
        ]
        events += [
            dict(
                id="r",
                object="chat.completion.chunk",
                model="fake",
                choices=[
                    dict(
                        index=0,
                        delta=dict(tool_calls=[dict(index=0, function=dict(arguments=p))]),
                        finish_reason=None,
                    )
                ],
            )
            for p in parts[1:]
        ]
        events += [
            dict(
                id="r",
                object="chat.completion.chunk",
                model="fake",
                choices=[dict(index=0, delta={}, finish_reason="tool_calls")],
            ),
            dict(
                id="r",
                object="chat.completion.chunk",
                model="fake",
                choices=[],
                usage=dict(prompt_tokens=12, completion_tokens=7, total_tokens=19),
            ),
        ]
        wire = "".join("data: " + json.dumps(e) + "\n\n" for e in events) + "data: [DONE]\n\n"
    else:
        events = [
            dict(
                type="message_start",
                message=dict(
                    id="r",
                    type="message",
                    role="assistant",
                    model="fake",
                    content=[],
                    stop_reason=None,
                    stop_sequence=None,
                    usage=dict(input_tokens=12, output_tokens=0),
                ),
            ),
            dict(
                type="content_block_start",
                index=0,
                content_block=dict(type="tool_use", id="c", name="submit_answer", input={}),
            ),
        ]
        events += [
            dict(type="content_block_delta", index=0, delta=dict(type="input_json_delta", partial_json=p))
            for p in parts
        ]
        events += [
            dict(type="content_block_stop", index=0),
            dict(
                type="message_delta",
                delta=dict(stop_reason="tool_use", stop_sequence=None),
                usage=dict(input_tokens=12, output_tokens=7),
            ),
            dict(type="message_stop"),
        ]
        wire = "".join("event: " + e["type"] + "\ndata: " + json.dumps(e) + "\n\n" for e in events)

    if kind == EndpointKind.OPENAI:
        reply = dict(
            id="r",
            object="chat.completion",
            model="fake",
            choices=[
                dict(
                    index=0,
                    message=dict(
                        role="assistant",
                        content=None,
                        tool_calls=[
                            dict(
                                id="c",
                                type="function",
                                function=dict(name="submit_answer", arguments=json.dumps({"answer": answer})),
                            )
                        ],
                    ),
                    finish_reason="tool_calls",
                )
            ],
            usage=dict(prompt_tokens=12, completion_tokens=7, total_tokens=19),
        )
    else:
        reply = dict(
            id="r",
            type="message",
            role="assistant",
            model="fake",
            content=[dict(type="tool_use", id="c", name="submit_answer", input={"answer": answer})],
            stop_reason="tool_use",
            stop_sequence=None,
            usage=dict(input_tokens=12, output_tokens=7),
        )

    def response(module, request):
        payload = json.loads(request.content)
        requests.append(payload)
        if payload.get("stream"):
            response_wire = wire
            if kind == EndpointKind.OPENAI and not payload.get("stream_options", {}).get("include_usage"):
                response_wire = (
                    "".join("data: " + json.dumps(e) + "\n\n" for e in events if "usage" not in e)
                    + "data: [DONE]\n\n"
                )
            return module.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=response_wire.encode(),
                request=request,
            )
        return module.Response(200, json=reply, request=request)

    def handle(self, request):
        return response(httpx, request)

    import httpx2

    def handle2(self, request):
        return response(httpx2, request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", handle)
    monkeypatch.setattr(httpx2.HTTPTransport, "handle_request", handle2)
    ep = Endpoint("fake", kind, "http://fake/v1" if kind == EndpointKind.OPENAI else "http://fake")
    model = default_chat_factory(ep, StageConfig(stage="qa_main", endpoint="fake", model="fake"), "fake-key")
    result = stream_call(model, endpoint=ep, deltas=deltas).run(lambda row: records.append(row) or 1)
    assert requests[0]["stream"] is True
    if kind == EndpointKind.OPENAI:
        assert requests[0].get("stream_options", {}).get("include_usage") is True
    assert len([d for d in deltas if d]) == 3
    assert "".join(deltas) == result.tool_calls[0].args["answer"] == answer
    assert records[0][7:9] == (12, 7)
    plain_records = []
    plain = stream_call(model, endpoint=ep).run(lambda row: plain_records.append(row) or 1)
    assert plain.tool_calls == result.tool_calls and plain.status == result.status
    assert plain_records[0][7:9] == records[0][7:9]
    assert not requests[-1].get("stream")
    assert "stream_options" not in requests[-1]

    from mailmgr.core.llm import LLM_MIGRATIONS
    from mailmgr.core.llm.runs import insert_run
    from mailmgr.core.store import Store

    store = Store(tmp_path / "usage")
    try:
        store.migrate(LLM_MIGRATIONS)
        with store.batch() as conn:
            insert_run(conn, records[0])
            insert_run(conn, plain_records[0])
        rows = store.writer.execute(
            "SELECT input_tokens,cached_input_tokens,output_tokens FROM ai_run ORDER BY id"
        ).fetchall()
        assert tuple(rows[0]) == tuple(rows[1]) == (12, None, 7)
    finally:
        store.close()


@pytest.mark.parametrize(
    ("body", "name"),
    [
        ("메일을 읽겠습니다", "read_mail"),
        ("답입니다", "submit_answer"),
        ("", "submit_answer"),
        ("글로 쓴 답", None),
    ],
)
def test_native_body_and_submission_stream_separately(body, name):
    class Model(StreamModel):
        def stream(self, *a, **kw):
            if body:
                yield AIMessageChunk(content=body)
            if name:
                args = {"answer": "답입니다"} if name == "submit_answer" else {}
                yield AIMessageChunk(
                    content="", tool_call_chunks=[dict(index=0, id="c", name=name, args=json.dumps(args))]
                )

    bodies, answers = [], []
    result = stream_call(
        Model(messages=iter([])),
        bodies=bodies,
        deltas=answers,
        tools=[SUBMIT, ToolSpec("read_mail", "read", {"type": "object", "properties": {}})],
    ).run(lambda _: 1)
    assert result.status == "done"
    assert "".join(bodies) == body
    assert answers == (["답입니다"] if name == "submit_answer" else [])
    assert [c.name for c in result.tool_calls] == ([name] if name else [])


def test_no_callback_keeps_invoke_path():
    class Model(StreamModel):
        def invoke(self, *a, **kw):
            return AIMessage(
                content="",
                tool_calls=[dict(id="c", name="submit_answer", args={"answer": "same"})],
                usage_metadata={"input_tokens": 2, "output_tokens": 1, "total_tokens": 3},
            )

        def stream(self, *a, **kw):
            pytest.fail("stream must not run")

    result = stream_call(Model(messages=iter([]))).run(lambda _: 1)
    assert result.tool_calls[0].args["answer"] == "same"


def test_streaming_unsupported_falls_back():
    class Model(StreamModel):
        def stream(self, *a, **kw):
            raise NotImplementedError("stream unsupported")

        def invoke(self, *a, **kw):
            return AIMessage(
                content="", tool_calls=[dict(id="c", name="submit_answer", args={"answer": "same"})]
            )

    result = stream_call(Model(messages=iter([])), deltas=[]).run(lambda _: 1)
    assert result.tool_calls[0].args["answer"] == "same"


def test_stream_interruption_retries_and_resets():
    import httpx

    calls = []

    class Model(StreamModel):
        def stream(self, *a, **kw):
            calls.append(1)
            yield AIMessageChunk(
                content="",
                tool_call_chunks=[dict(name="submit_answer", args='{"answer":"old', id="c", index=0)],
            )
            if len(calls) == 1:
                raise httpx.ReadError("synthetic_disconnect")
            yield AIMessageChunk(
                content="", tool_call_chunks=[dict(name=None, args='new"}', id=None, index=0)]
            )

    deltas, records = [], []
    clock = [0.0]
    result = stream_call(
        Model(messages=iter([])),
        deltas=deltas,
        limiter=RateLimiter(clock=lambda: clock[0], sleep=lambda n: clock.__setitem__(0, clock[0] + n)),
    ).run(lambda row: records.append(row) or 1)
    assert deltas == ["old", "", "old", "new"]
    assert len(records) == 2 and result.tool_calls[0].args["answer"] == "oldnew"


def test_json_content_stream_uses_answer_extractor():
    class Model(StreamModel):
        def stream(self, *a, **kw):
            for part in ['{"tool":"submit_answer","args":{"answer":"one', '\\ntwo"}}']:
                yield AIMessageChunk(content=part)

    deltas = []
    result = stream_call(Model(messages=iter([])), deltas=deltas, json_mode=True).run(lambda _: 1)
    assert deltas == ["one", "\ntwo"] and result.tool_calls[0].args["answer"] == "one\ntwo"


@pytest.mark.parametrize("rejection", ["stream not supported", "stream_options is unsupported"])
def test_http_streaming_unsupported_records_both_sends(monkeypatch, rejection):
    import httpx2

    from mailmgr.core.llm.gateway import default_chat_factory

    requests, deltas, records = [], [], []

    def handle(self, request):
        payload = json.loads(request.content)
        requests.append(payload)
        if payload.get("stream"):
            if "stream_options" in rejection:
                assert payload.get("stream_options", {}).get("include_usage") is True
            return httpx2.Response(
                400,
                json={"error": {"message": rejection, "type": "invalid_request_error"}},
                request=request,
            )
        return httpx2.Response(
            200,
            json=dict(
                id="r",
                object="chat.completion",
                model="fake",
                choices=[
                    dict(
                        index=0,
                        message=dict(
                            role="assistant",
                            content=None,
                            tool_calls=[
                                dict(
                                    id="c",
                                    type="function",
                                    function=dict(name="submit_answer", arguments='{"answer":"synthetic"}'),
                                )
                            ],
                        ),
                        finish_reason="tool_calls",
                    )
                ],
                usage=dict(prompt_tokens=2, completion_tokens=1, total_tokens=3),
            ),
            request=request,
        )

    monkeypatch.setattr(httpx2.HTTPTransport, "handle_request", handle)
    ep = Endpoint("fake", EndpointKind.OPENAI, "http://fake/v1")
    model = default_chat_factory(ep, StageConfig(stage="qa_main", endpoint="fake", model="fake"), "fake")
    result = stream_call(model, endpoint=ep, deltas=deltas).run(lambda row: records.append(row) or 1)
    assert result.tool_calls[0].args["answer"] == "synthetic"
    assert len(requests) == 2 and [row[9] for row in records] == ["failed", "done"]
    assert records[-1][7:9] == (2, 1)


def test_format_retry_discards_previous_attempt_deltas():
    calls, deltas, records = [], [], []

    class Model(StreamModel):
        def stream(self, *a, **kw):
            calls.append(1)
            argument = '{"answer":"old' if len(calls) == 1 else '{"answer":"new"}'
            yield AIMessageChunk(
                content="", tool_call_chunks=[dict(name="submit_answer", args=argument, id="c", index=0)]
            )

    result = stream_call(Model(messages=iter([])), deltas=deltas, retries=1).run(
        lambda row: records.append(row) or 1
    )
    assert deltas == ["old", "", "new"]
    assert result.attempts == 2 and result.tool_calls[0].args["answer"] == "new"
    assert [row[9] for row in records] == ["failed", "done"]
