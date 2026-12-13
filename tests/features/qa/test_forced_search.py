import pytest
from langchain_core.messages import HumanMessage, ToolMessage

from mailmgr.core.llm.gateway import LlmResult
from mailmgr.features.qa import graph
from mailmgr.features.qa.domain.limits import FINAL_GRACE_S, Budget
from mailmgr.features.qa.tools import Executor

from .fakes import BODY, Coverage, covered, setup, signed, tool

QUESTION = "  납품일은  언제인가요? "
NOTICE = (
    "근거를 찾지 않고 답을 냈습니다. 아래는 질문 글로 찾은 근거입니다. "
    "근거를 읽고 답에 근거 번호를 붙여 submit_answer로 다시 내세요. "
    "더 필요하면 도구를 부르세요. 정말 메일에 없으면 다시 모른다고 내도 됩니다."
)


def unknown(*not_found):
    return tool("submit_answer", answer="", not_found=list(not_found))


def grade():
    return {"quotes": [{"source": 1, "quote": BODY}]}


def forced_steps(result):
    return [step for step in result.process["steps"] if step.get("forced")]


def test_searches_after_unknown_and_checks_resubmission():
    answer = tool("submit_answer", answer="납품은 11월 20일입니다. [1]", not_found=[])
    deps = setup(
        unknown("납품일"),
        grade(),
        answer,
        covered("검수일"),
        answer,
        {"units": [{"n": 1, "supported": True}]},
    )
    events = []
    budget = Budget()

    result = graph.run(QUESTION, deps=deps, budget=budget, trace=events.append)

    assert result.answer.outcome == "answered" and result.answer.citations[0].mail_id == 1
    assert result.main_calls == budget.calls == 3
    assert result.llm_calls == 6
    assert [stage for stage, *_ in deps.llm.calls] == [
        "qa_main",
        "qa_semantic_search",
        "qa_main",
        "qa_coverage",
        "qa_main",
        "qa_verify",
    ]
    (search,) = deps.search.calls
    query, conditions = search
    assert query == QUESTION
    assert {key: conditions[key] for key in ("date_from", "date_to", "mail_ids", "in_attachments")} == {
        "date_from": None,
        "date_to": None,
        "mail_ids": None,
        "in_attachments": False,
    }
    (step,) = forced_steps(result)
    assert step["tool"] == "semantic_search"
    assert step["conditions"] == {"query": QUESTION, "in_attachments": False}
    assert step["evidence_count"] == 1
    (event,) = [e for e in events if e.get("name") == "semantic_search" and e.get("phase") == "end"]
    assert event["kind"] == "tool" and event["span"] == "t:forced-search" and event["forced"]
    correction = deps.llm.calls[2][1][-1]
    assert isinstance(correction, HumanMessage)
    assert event["args"] == {"query": QUESTION} and BODY in event["result"]
    assert correction.text == f"{NOTICE}\n{event['result']}\n이전에 제출한 답:\n\n이전 not_found: 납품일"
    assert "제출한 답이 질문의 아래 항목에 답하지 않았습니다." in deps.llm.calls[4][1][-1].text


def test_plan_and_calculate_do_not_count_as_search():
    submitted = tool("submit_answer", answer="21일은 토요일입니다. [1]", not_found=["납품일"])
    deps = setup(
        signed(
            tool("plan", items=[{"text": "납품일", "done": True}]),
            tool("calculate", expression='date("2026-11-20") + days(1)', sources=[]),
        ),
        submitted,
        grade(),
        unknown(),
        covered(),
    )
    result = graph.run(QUESTION, deps=deps)

    assert [step["tool"] for step in result.process["steps"]] == [
        "plan",
        "calculate",
        "semantic_search",
        "check_plan",  # 목록이 끝나 있어 되돌리지 않고 기록만
        "check_coverage",
    ]
    assert len(forced_steps(result)) == 1
    assert deps.llm.calls[3][1][-1].text.endswith(
        "이전에 제출한 답:\n21일은 토요일입니다. [1]\n이전 not_found: 납품일"
    )


def test_executed_search_even_without_evidence_suppresses_forced_search():
    deps = setup(tool("thread_status", id="mail:999"), unknown(), covered())
    result = graph.run(QUESTION, deps=deps)

    assert [step["tool"] for step in result.process["steps"]] == ["thread_status", "check_coverage"]
    assert not deps.search.calls


def test_blocked_call_does_not_count_as_search(monkeypatch):
    class SeededExecutor(Executor):
        def __init__(self, *args):
            super().__init__(*args)
            # 이번 턴의 첫 단계부터 중복 차단만 있는 경우를 만든다.
            self._previous_calls[("thread_status", '{"id": "mail:999", "view": "overview"}')] = range(1, 1)

    monkeypatch.setattr(graph, "Executor", SeededExecutor)
    deps = setup(tool("thread_status", id="mail:999"), unknown(), grade(), unknown(), covered())
    result = graph.run(QUESTION, deps=deps)

    assert result.process["steps"][0]["repeated"] is True
    assert len(forced_steps(result)) == 1


def test_main_cannot_repeat_forced_search_conditions():
    deps = setup(
        unknown(),
        grade(),
        tool("semantic_search", query="납품일은 언제인가요?", in_attachments=False),
        unknown(),
        covered(),
    )
    result = graph.run(QUESTION, deps=deps)

    assert len(deps.search.calls) == 1 and len(forced_steps(result)) == 1
    assert result.process["steps"][1]["repeated"] is True
    repeated = deps.llm.calls[3][1][-1]
    assert isinstance(repeated, ToolMessage)
    assert "이미 본 결과입니다. 앞 결과의 근거 번호 [1]를 쓰세요" in repeated.text


@pytest.mark.parametrize("reason", ["final", "exhausted", "time"])
def test_forced_search_uses_coverage_skip_conditions(reason):
    budget = Budget(max_calls=1) if reason != "time" else Budget(time_limit_s=29, clock=lambda: 0.0)
    responses = [LlmResult("도구 없는 글", 1, "fake", "fake")] if reason == "final" else []
    deps = setup(*responses, unknown())
    result = graph.run(QUESTION, deps=deps, budget=budget)

    assert not deps.search.calls and not result.process["steps"]
    assert result.main_calls == 1 and result.answer.outcome == "unknown"
    if reason == "final":
        assert [spec.name for spec in deps.llm.calls[-1][2]] == ["submit_answer"]


@pytest.mark.parametrize("failure", [RuntimeError("합성 오류"), TimeoutError("단계 시간 초과")])
def test_failed_search_falls_through_to_coverage_once(failure):
    deps = setup(unknown(), failure, covered("검수일"), unknown())
    result = graph.run(QUESTION, deps=deps)

    assert len(deps.search.calls) == 1 and result.main_calls == 2
    assert [stage for stage, *_ in deps.llm.calls] == [
        "qa_main",
        "qa_semantic_search",
        "qa_coverage",
        "qa_main",
    ]
    assert "제출한 답이 질문의 아래 항목에 답하지 않았습니다." in deps.llm.calls[-1][1][-1].text


def test_forced_search_propagates_cancellation():
    deps = setup(unknown(), InterruptedError("stopped"), covered())
    with pytest.raises(InterruptedError, match="stopped"):
        graph.run(QUESTION, deps=deps)


def test_forced_search_propagates_turn_timeout():
    clock = [0.0]
    budget = Budget(clock=lambda: clock[0])
    deps = setup(unknown(), grade(), covered())

    def expire_on_evidence():
        if deps.llm.calls[-1][0] == "qa_semantic_search":
            clock[0] = budget.time_limit_s + FINAL_GRACE_S

    deps.llm.after_call = expire_on_evidence
    with pytest.raises(TimeoutError, match="timeout"):
        graph.run(QUESTION, deps=deps, budget=budget)


def test_rule_4_attributes_before_forcing_search():
    unmatched = tool("submit_answer", answer="근거 없는 사실입니다.", not_found=[])
    deps = setup(
        unmatched,
        grade(),
        unmatched,
        unknown(),
    )
    result = graph.run(QUESTION, deps=deps)

    assert result.main_calls == 3 and len(forced_steps(result)) == 1
    calls = [call for call in deps.llm.calls if call[0] == "qa_main"]
    assert calls[1][1][-1].text.startswith(NOTICE)
    assert "아래 문장 끝에 근거 번호가 없어" in calls[2][1][-1].text
    steps = result.process["steps"]
    forced_index = next(i for i, step in enumerate(steps) if step.get("forced"))
    tools = [step["tool"] for step in steps]
    assert tools.index("attribute") < forced_index < tools.index("check_evidence")


def test_graph_truncates_forced_query_to_2000_chars():
    question = "가" * 2000 + "나"
    deps = setup(unknown(), grade(), unknown(), Coverage({"parts": []}))
    compiled = graph.build_graph(question, deps=deps, budget=Budget(), check_cancel=lambda: None)
    initial = dict(
        messages=[],
        pending=(),
        draft=None,
        not_found=(),
        attributed=(),
        attribute_step=None,
        checked=False,
        plan_checked=False,
        list_checked=False,
        forced_search_attempted=False,
        final=False,
        keep=(),
        result=None,
    )
    result = compiled.invoke(initial)["result"]

    assert result.answer.outcome == "unknown"
    assert deps.search.calls[0][0] == "가" * 2000


def test_no_forced_search_when_semantic_search_is_off():
    """설정 → 도구에서 semantic_search를 끄면 근거 없는 답에도 대신 찾기를 하지 않는다(2026-12-03)."""
    from dataclasses import replace

    from mailmgr.features.qa.settings import ToolChoice

    deps = replace(
        setup(unknown("납품일"), covered()),
        tools=ToolChoice({"qa_main": frozenset({"semantic_search"})}, frozenset()),
    )
    result = graph.run(QUESTION, deps=deps)

    assert not forced_steps(result)
    assert not deps.search.calls
    assert [stage for stage, *_ in deps.llm.calls] == ["qa_main", "qa_coverage"]
