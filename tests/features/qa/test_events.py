import json

import pytest
from langchain_core.messages import HumanMessage

from mailmgr.features.qa import ports
from mailmgr.features.qa.compact import message_chars
from mailmgr.features.qa.domain.limits import Budget
from mailmgr.features.qa.events import EventBuffer
from mailmgr.features.qa.graph import ObservedLlm, run

from .fakes import BODY, FakeLlm, setup, tool


def test_main_context_event_uses_last_attempt_and_reports_limit():
    events, measured = [], []
    deps = setup(
        tool("list_mails", group_by="sender"),
        tool("submit_answer", answer="", not_found=[]),
        per_call=ports.TokenUsage(500, 0, 20),
        context_limit=8192,
    )
    run("몇 통?", deps=deps, event=events.append, observe_context=measured.append)
    indices = [i for i, e in enumerate(events) if e["type"] == "context" and not e["estimated"]]
    assert len([e for e in events if e["type"] == "context" and e["estimated"]]) == 2
    assert len(indices) == len(measured) == 2
    for i in indices:
        assert events[i - 1]["type"] == "model_end" and events[i - 1]["stage"] == "qa_main"
        assert events[i] == dict(type="context", tokens=500, limit=8192, threshold=6144, estimated=False)
    assert all(
        context.sent_chars > sum(map(message_chars, call[1]))
        for context, call in zip(measured, (c for c in deps.llm.calls if c[0] == "qa_main"), strict=True)
    )


def test_context_is_last_attempt_not_sum():
    events, measured = [], []

    def response(_):
        sink = ports.usage_sink.get()
        assert sink is not None
        sink.extend(
            [
                ports.AttemptUsage(ports.TokenUsage(300, 0, 5), 6144),
                ports.AttemptUsage(ports.TokenUsage(450, 300, 7), 8192),
                ports.AttemptUsage(ports.TokenUsage(0, 0, 1), 8192),
            ]
        )
        return tool("submit_answer", answer="", not_found=[])

    run("질문", deps=setup(response), event=events.append, observe_context=measured.append)
    assert [(c.tokens, c.limit) for c in measured] == [(450, 8192)]
    assert next(event for event in events if event["type"] == "context")["tokens"] == 450
    assert ports.usage_sink.get() is None


def test_failed_main_call_still_reports_context():
    events, measured = [], []
    observed = ObservedLlm(
        FakeLlm(RuntimeError("synthetic"), per_call=ports.TokenUsage(450, 0, 7), context_limit=8192),
        lambda _: None,
        events.append,
        observe_context=measured.append,
    )
    with pytest.raises(RuntimeError, match="synthetic"):
        observed.call("qa_main", [HumanMessage("질문")])
    assert [(c.tokens, c.limit) for c in measured] == [(450, 8192)]
    assert [event["type"] for event in events[-3:]] == ["model_end", "context", "tokens"]
    assert events[-3]["status"] == "failed"
    assert ports.usage_sink.get() is None


def test_subagent_tool_end_carries_its_tokens_only():
    events = []
    deps = setup(
        tool("list_mails", group_by="sender"),
        tool("semantic_search", query="일정"),
        {"quotes": [{"source": 1, "quote": "정확하지 않은 인용"}]},
        {"quotes": [{"source": 1, "quote": BODY}]},
        tool("submit_answer", answer="", not_found=[]),
        per_call=ports.TokenUsage(30, 10, 4),
        context_limit=8192,
    )
    run("언제?", deps=deps, event=events.append)
    first, second = [event for event in events if event["type"] == "tool_end"]
    assert "tokens" not in first
    assert second["tokens"] == {"input": 60, "cached_input": 20, "output": 8}


def test_events_observe_graph_without_changing_answer():
    def deps():
        return setup(
            tool("list_mails"),
            tool("submit_answer", answer="1통입니다. [1]", not_found=[]),
            {"units": [{"n": 1, "supported": True}]},
        )

    events = []
    plain = run("몇 통?", deps=deps())
    result = run("몇 통?", deps=deps(), event=events.append)
    assert result.answer == plain.answer
    assert result.main_calls == plain.main_calls
    assert [e["type"] for e in events].count("model_start") == result.llm_calls
    assert [e["outcome"] for e in events if e["type"] == "draft"] == ["accepted"]
    assert next(e for e in events if e["type"] == "verify")["kept"] == 1
    assert all(
        isinstance(v, (int, float)) for e in events if e["type"] == "tool_end" for v in e["summary"].values()
    )


def test_final_and_unsourced_events():
    events = []
    run(
        "몇 통?",
        deps=setup(
            tool("list_mails"),
            tool("submit_answer", answer="근거 없음", not_found=[]),
            tool("submit_answer", answer="", not_found=[]),
        ),
        event=events.append,
        budget=Budget(max_calls=2),
    )
    assert [e["outcome"] for e in events if e["type"] == "draft"] == ["unsourced", "final"]
    unsourced = next(e for e in events if e["type"] == "draft" and e["outcome"] == "unsourced")
    assert unsourced["unsourced_count"] == 1
    assert "missing" not in unsourced


def test_buffer_bounds_and_end():
    buffer = EventBuffer(clock=lambda: 1)
    for _ in range(510):
        buffer.emit({"type": "draft_delta", "attempt": 1, "text": "x" * 1000})
    buffer.emit({"type": "draft", "attempt": 1, "text": "y" * 210000, "outcome": "accepted"})
    buffer.end("done")
    snapshot = buffer.snapshot()
    assert snapshot["truncated"]
    assert len(snapshot["events"]) <= 500
    assert (
        sum(len(e.get("text", "")) for e in snapshot["events"] if e["type"] in {"draft", "draft_delta"})
        <= 200000
    )
    assert snapshot["events"][-1]["type"] == "end"
    assert snapshot["events"][-2]["type"] == "draft"
    assert len(json.dumps(snapshot)) < 250000


def test_forced_search_coverage_repeated_and_verify_removed_events():
    from .fakes import BODY, covered

    events = []
    deps = setup(
        tool("submit_answer", answer="", not_found=["date"]),
        {"quotes": [{"source": 1, "quote": BODY}]},
        tool("list_mails"),
        tool("list_mails"),
        tool("submit_answer", answer="합성 사실입니다. [1]", not_found=[]),
        covered("missing"),
        tool("submit_answer", answer="합성 사실입니다. [1]", not_found=["missing"]),
        {"units": [{"n": 1, "supported": False}]},
        per_call=ports.TokenUsage(25, 10, 4),
        context_limit=8192,
    )
    # 마지막 메인 호출에서 제출해 기존 관문과 근거 확인 사건을 함께 확인한다.
    run("date?", deps=deps, event=events.append, budget=Budget(max_calls=5))
    assert [e["outcome"] for e in events if e["type"] == "draft"] == ["forced_search", "coverage", "accepted"]
    drafts = {e["outcome"]: e for e in events if e["type"] == "draft"}
    assert drafts["coverage"]["missing"] == ["missing"]
    assert "unsourced_count" not in drafts["forced_search"]
    assert "missing" not in drafts["accepted"]
    forced = next(e for e in events if e["type"] == "tool_start")
    assert forced["forced"]
    assert next(e for e in events if e["type"] == "tool_end" and e["id"] == forced["id"])["tokens"] == {
        "input": 25,
        "cached_input": 10,
        "output": 4,
    }
    assert any(e["repeated"] for e in events if e["type"] == "tool_end")
    assert next(e for e in events if e["type"] == "verify")["removed"][0]["reason"] == "unsupported"
    # Source body is allowed only in drafts/removed sentences, never in tool results.
    assert BODY not in json.dumps(
        [e for e in events if e["type"] not in {"draft", "draft_delta", "verify"}], ensure_ascii=False
    )


def test_failed_model_has_end_event_and_tokens():
    import pytest

    events = []
    with pytest.raises(RuntimeError):
        run("synthetic", deps=setup(RuntimeError("private")), event=events.append)
    assert events[-2] == dict(type="model_end", stage="qa_main", call=1, status="failed")
    assert events[-1]["type"] == "tokens"
    assert "private" not in json.dumps(events)


def test_buffer_discards_model_tokens_stage_in_order():
    buffer = EventBuffer()
    buffer.emit(dict(type="model_start", call=1))
    for _ in range(500):
        buffer.emit(dict(type="stage", node="agent"))
    assert not any(e["type"] == "model_start" for e in buffer.snapshot()["events"])
    buffer.emit(dict(type="draft", text="final", attempt=1, outcome="final"))
    buffer.end("failed", "timeout")
    assert len(buffer.snapshot()["events"]) == 500
    assert buffer.snapshot()["events"][-2]["text"] == "final"


def test_interrupted_preserves_saved_events_and_applies_bound():
    saved = {"events": [dict(seq=n + 1, t=n, type="stage", node="agent") for n in range(500)]}
    process = EventBuffer.interrupted(saved)
    assert process["truncated"] and len(process["events"]) == 500
    assert process["events"][0]["seq"] == 2
    assert process["events"][-1]["seq"] == 501
    assert process["events"][-1]["t"] >= 499
    assert process["events"][-1]["error"] == "interrupted"


def test_observed_stream_only_main_and_compact_progress():
    from langchain_core.messages import HumanMessage

    from mailmgr.core.llm.gateway import LlmResult
    from mailmgr.features.qa.graph import ObservedLlm

    from .fakes import FakeLlm

    stages, events = [], []

    class Llm(FakeLlm):
        def call(self, stage, messages, *, on_delta=None, **kwargs):
            if stage == "qa_main":
                assert on_delta is not None
                on_delta("old")
                on_delta("")
                on_delta("new")
            else:
                assert on_delta is None
            return super().call(stage, messages, **kwargs)

    observed = ObservedLlm(
        Llm(*[LlmResult("synthetic", 1, "fake", "fake")] * 3), lambda _: None, events.append, stages.append
    )
    for stage in ("qa_compact", "qa_explore", "qa_main"):
        observed.call(stage, [HumanMessage("synthetic")])
    assert stages == ["compact", "prepare"]
    deltas = [e for e in events if e["type"] == "draft_delta"]
    assert [e["attempt"] for e in deltas] == [1, 1, 1]
    assert deltas[1]["reset"]


def test_observed_thinking_coalesces_and_flushes_in_order():
    from langchain_core.messages import HumanMessage

    from mailmgr.core.llm.gateway import LlmResult
    from mailmgr.features.qa.graph import ObservedLlm

    from .fakes import FakeLlm

    events = []

    class Llm(FakeLlm):
        def call(self, stage, messages, *, on_delta=None, on_thinking=None, **kwargs):
            if stage == "qa_main":
                assert on_thinking is not None
                for piece in "생각을 조금씩":
                    on_thinking(piece)
                on_delta("초안")
                on_thinking("x" * 900)
                on_thinking("끝")
            else:
                assert on_thinking is None
            return super().call(stage, messages, **kwargs)

    observed = ObservedLlm(
        Llm(*[LlmResult("synthetic", 1, "fake", "fake")] * 2), lambda _: None, events.append
    )
    observed.call("qa_explore", [HumanMessage("synthetic")])
    observed.call("qa_main", [HumanMessage("synthetic")])
    main = next(i for i, e in enumerate(events) if e.get("stage") == "qa_main")
    kinds = [e["type"] for e in events[main:] if e["type"] in {"thinking_delta", "draft_delta", "model_end"}]
    thoughts = [e for e in events if e["type"] == "thinking_delta"]
    # 잘게 온 조각은 묶이고, 초안 조각과 호출 끝 앞에서 남은 생각을 먼저 낸다.
    assert thoughts[0]["text"] == "생각을 조금씩"
    assert kinds.index("draft_delta") == 1
    assert kinds[-2] == "thinking_delta" and kinds[-1] == "model_end"
    assert "".join(e["text"] for e in thoughts) == "생각을 조금씩" + "x" * 900 + "끝"
    assert len(thoughts) <= 4
    assert {(e["call"], e["attempt"]) for e in thoughts} == {(2, 1)}


def test_buffer_drops_thinking_first_and_redacts_it():
    buffer = EventBuffer(clock=lambda: 1)
    buffer.emit(dict(type="draft_delta", attempt=1, text="초안"))
    for _ in range(600):
        buffer.emit(dict(type="thinking_delta", call=1, attempt=1, text="생각"))
    events = buffer.snapshot()["events"]
    assert len(events) <= 500 and events[0]["type"] == "draft_delta"
    buffer.redact()
    assert all(e["text"] == "" for e in buffer.snapshot()["events"] if e["type"] == "thinking_delta")


def test_observation_keeps_rejected_draft_sources_without_changing_answer():
    observed, events = [], []
    result = run(
        "synthetic",
        deps=setup(
            tool("thread_status", id="mail:1", view="overview"),
            tool("submit_answer", answer="synthetic [2]\n\nunsourced", not_found=[]),
            tool("submit_answer", answer="", not_found=[]),
        ),
        event=events.append,
        observe_ledger=observed.append,
    )
    assert result.answer.mail_ids == ()
    assert observed[0].mail_ids == frozenset({1})
    assert any(e.get("outcome") == "unsourced" for e in events)
