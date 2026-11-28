import json

import pytest
from langchain_core.messages import HumanMessage

from mailmgr.core.llm.gateway import BudgetExhausted, LlmResult
from mailmgr.features.qa.domain.limits import Budget
from mailmgr.features.qa.graph import run

from .fakes import Coverage, covered, setup, tool

QUESTION = "납품일과 담당자는?"
DELIVERY = "납품일은 11월 20일입니다."
OWNER = "담당자는 한별입니다."
INCORRECT = "다른 참석자는 윤솔입니다."
GUIDANCE = (
    "문장마다 그 내용이 실린 근거 번호를 모두 붙이세요(같은 메일의 다른 근거 번호도 됩니다). "
    "근거가 모자라면 더 찾고, 찾을 수 없는 부분은 빼거나 not_found에 넣어 submit_answer로 다시 내세요."
)


def submit(answer, *missing):
    return tool("submit_answer", answer=answer, not_found=list(missing))


def verdict(*supported):
    return {"units": [dict(n=i, supported=value) for i, value in enumerate(supported, 1)]}


def check_steps(result):
    return [step for step in result.process["steps"] if step["tool"] == "check_evidence"]


def stages(deps):
    return [stage for stage, *_ in deps.llm.calls]


def payload(messages):
    return json.loads(messages[0].text.split("\n", 1)[1])


def test_empty_after_verification_can_correct_evidence_numbers():
    rejected = DELIVERY + "가" * 120
    deps = setup(
        tool("thread_status", id="mail:1"),
        submit(f"{rejected} [1]", "검수일"),
        verdict(False),
        submit(f"{rejected} [1,2]"),
        verdict(True),
    )
    events = []
    result = run(QUESTION, deps=deps, event=events.append, budget=Budget(clock=lambda: 0))

    assert result.answer.outcome == "answered"
    assert result.answer.removed_count == 0 and result.process["removed"] == []
    assert result.process["cited"] == [1, 2]
    assert result.answer.not_found == ()
    assert isinstance(message := deps.llm.calls[4][1][-1], HumanMessage)
    assert rejected[:120] in message.text and rejected not in message.text
    assert "[1]" in message.text and "검수일" in message.text
    assert "인용한 근거만으로 이 문장 전체가 받쳐지지 않았습니다" in message.text
    assert GUIDANCE in message.text
    assert stages(deps) == ["qa_main", "qa_main", "qa_coverage", "qa_verify", "qa_main", "qa_verify"]
    assert check_steps(result) == [
        dict(tool="check_evidence", removed=1, sent_back=True, seconds=0),
        dict(tool="check_evidence", removed=0, sent_back=False, seconds=0),
    ]
    relevant = [(e["type"], e.get("outcome")) for e in events if e["type"] in {"draft", "verify"}]
    assert relevant == [
        ("draft", "accepted"),
        ("verify", None),
        ("draft", "verify"),
        ("draft", "accepted"),
        ("verify", None),
    ]
    resend = next(e for e in events if e.get("outcome") == "verify")
    assert resend["removed_count"] == 1 and resend["attempt"] == 2


def test_missing_after_pruning_retries_and_reuses_both_verdicts_without_submit_gates():
    deps = setup(
        tool("thread_status", id="mail:1"),
        submit(f"{DELIVERY} [2]\n\n{OWNER} [1]\n\n{INCORRECT} [1,2]", "검수일"),
        verdict(True, False, False),
        covered("담당자"),
        submit(f"{DELIVERY} [2]\n\n{OWNER} [1,2]\n\n{INCORRECT} [2,1]\n\n출처 없는 글"),
        {"units": [dict(n=2, supported=True)]},
    )
    result = run(QUESTION, deps=deps)

    assert stages(deps) == [
        "qa_main",
        "qa_main",
        "qa_coverage",
        "qa_verify",
        "qa_coverage",
        "qa_main",
        "qa_verify",
    ]
    assert payload(deps.llm.calls[4][1]) == dict(
        question=QUESTION, answer=f"{DELIVERY} [2]", not_found=["검수일"]
    )
    correction = deps.llm.calls[5][1][-1].text
    assert "담당자" in correction and f"{DELIVERY} [2]" in correction and "검수일" in correction
    assert [u["text"] for u in payload(deps.llm.calls[6][1])["units"]] == [OWNER]
    assert OWNER in result.answer.answer_md and INCORRECT not in result.answer.answer_md
    assert "출처 없는 글" not in result.answer.answer_md
    assert result.process["cited"] == [1, 2]
    assert result.process["removed"] == [
        dict(text=INCORRECT, reason="unsupported", evidence=[2, 1]),
        dict(text="출처 없는 글", reason="unsourced"),
    ]
    assert [s["sent_back"] for s in check_steps(result)] == [True, False]


@pytest.mark.parametrize("post_coverage", [covered(), Coverage(RuntimeError("합성 장애")), Coverage({})])
def test_coverage_complete_or_failed_keeps_first_answer(post_coverage):
    deps = setup(
        tool("thread_status", id="mail:1"),
        submit(f"{DELIVERY} [2]\n\n{OWNER} [1]"),
        verdict(True, False),
        post_coverage,
    )
    result = run(QUESTION, deps=deps)

    assert stages(deps) == ["qa_main", "qa_main", "qa_coverage", "qa_verify", "qa_coverage"]
    assert result.answer.removed_count == 1 and result.main_calls == 2
    assert OWNER not in result.answer.answer_md
    assert [s["sent_back"] for s in check_steps(result)] == [False]


@pytest.mark.parametrize("condition", ["final", "calls", "time"])
def test_verification_retry_respects_call_and_time_budget(condition):
    clock = [0.0]
    deps = setup(
        tool("thread_status", id="mail:1"),
        submit(f"{DELIVERY} [2]"),
        verdict(False),
        after_call=lambda: clock.__setitem__(0, 61) if condition == "time" else None,
    )
    max_calls = {"final": 1, "calls": 2, "time": 8}[condition]
    result = run(
        QUESTION, deps=deps, budget=Budget(max_calls=max_calls, time_limit_s=90, clock=lambda: clock[0])
    )

    assert stages(deps) == ["qa_main", "qa_main", "qa_verify"]
    assert ("limit_reached" in result.answer.notices) == (condition == "final")
    assert result.answer.outcome == "unknown"
    assert [s["sent_back"] for s in check_steps(result)] == [False]


def test_fewer_supported_units_keep_first_diagnostics_after_more_search():
    deps = setup(
        tool("thread_status", id="mail:1"),
        submit(f"{DELIVERY} [2]\n\n{OWNER} [1]", "검수일"),
        verdict(True, False),
        covered("담당자"),
        tool("list_mails"),
        submit(f"{INCORRECT} [3]"),
        verdict(False),
    )
    result = run(QUESTION, deps=deps)

    assert DELIVERY in result.answer.answer_md and result.answer.not_found == ("검수일",)
    assert result.process["cited"] == [2]
    assert result.process["removed"] == [dict(text=OWNER, reason="unsupported", evidence=[1])]
    assert [e["n"] for e in result.process["ledger"]] == [1, 2]
    assert result.ledger.numbers == {1, 2, 3, 4}
    assert stages(deps).count("qa_coverage") == 2
    assert [s["sent_back"] for s in check_steps(result)] == [True, False]


@pytest.mark.parametrize(
    "retry",
    [
        tool("submit_answer", answer=123, not_found=[]),
        LlmResult("그냥 답", 1, "fake", "fake"),
        RuntimeError("합성 장애"),
        TimeoutError(),
        BudgetExhausted(),
    ],
)
def test_invalid_or_failed_retry_uses_first_verification(retry):
    deps = setup(
        tool("thread_status", id="mail:1"),
        submit(f"{DELIVERY} [2]\n\n{OWNER} [1]", "검수일"),
        verdict(True, False),
        covered("담당자"),
        retry,
    )
    result = run(QUESTION, deps=deps)

    assert DELIVERY in result.answer.answer_md and result.answer.not_found == ("검수일",)
    assert stages(deps)[-2:] == ["qa_coverage", "qa_main"]
    assert stages(deps).count("qa_verify") == 1
    assert result.process["cited"] == [2]


@pytest.mark.parametrize("interrupted", [False, True])
def test_retry_still_respects_turn_timeout_and_cancellation(interrupted):
    clock = [0.0]

    def after_call():
        if len(deps.llm.calls) == 5:
            clock[0] = 150

    def cancel():
        if interrupted and clock[0]:
            raise InterruptedError()

    deps = setup(
        tool("thread_status", id="mail:1"),
        submit(f"{DELIVERY} [1]"),
        verdict(False),
        submit(f"{DELIVERY} [2]"),
        after_call=after_call,
    )
    with pytest.raises(InterruptedError if interrupted else TimeoutError):
        run(QUESTION, deps=deps, budget=Budget(time_limit_s=90, clock=lambda: clock[0]), check_cancel=cancel)


@pytest.mark.parametrize("placeholder", ["not_found", "None", " ", "없음"])
def test_placeholder_not_found_entries_are_dropped(placeholder):
    deps = setup(
        tool("thread_status", id="mail:1"),
        submit(f"{DELIVERY} [1]", placeholder, "검수일"),
        verdict(True),
    )
    result = run(QUESTION, deps=deps, budget=Budget(clock=lambda: 0))

    assert result.answer.not_found == ("검수일",)
