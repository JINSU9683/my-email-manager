"""진단용 기록(P3 개선 2차 J3): 도구가 새로 등록한 근거 번호 범위와 답이 인용한 번호. 답은 그대로."""

from mailmgr.features.qa import graph
from mailmgr.features.qa.domain.limits import Budget

from .fakes import BODY, covered, setup, tool


def test_steps_record_new_evidence_range_and_process_records_cited_numbers():
    deps = setup(
        tool("find_evidence", query="납품일"),
        {"candidates": [{"n": 1, "relevant": True, "quotes": [BODY]}]},
        tool("submit_answer", answer="납품은 11월 20일입니다. [1]\n\n검수는 21일입니다. [1]", not_found=[]),
        covered(),
        {"units": [{"n": 1, "supported": True}, {"n": 2, "supported": False}]},
    )

    result = graph.run("납품일은?", deps=deps, budget=Budget())

    (step,) = [s for s in result.process["steps"] if s["tool"] == "find_evidence"]
    assert step["numbers"] == [1, 1]
    assert result.process["cited"] == [1]
    assert result.process["ledger"] == [{"n": 1, "kind": "passage", "mail": 1}]
    (removed,) = result.process["removed"]
    assert removed["reason"] == "unsupported" and removed["evidence"] == [1]


def test_step_without_new_evidence_records_empty_range():
    deps = setup(
        tool("todo_write", items=[{"text": "납품일", "status": "not_found"}]),
        tool("submit_answer", answer="", not_found=["납품일"]),
    )

    result = graph.run("납품일은?", deps=deps, budget=Budget())

    (step,) = [s for s in result.process["steps"] if s["tool"] == "todo_write"]
    assert step["numbers"] == []
