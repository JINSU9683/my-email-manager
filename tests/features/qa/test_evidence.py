from dataclasses import replace

import pytest

from mailmgr.core.llm.gateway import LlmResult, LlmUnavailable
from mailmgr.features.qa import evidence
from mailmgr.features.qa.domain.ledger import Ledger
from mailmgr.features.qa.domain.limits import Budget
from mailmgr.features.qa.ports import FileRef, MailText, RelatedThread, SearchOutcome
from mailmgr.features.qa.tools import Executor

from .fakes import BODY, LOCAL_DISABLED, local_deps, row, setup, tool

GOOD = {
    "candidates": [{"n": 1, "relevant": True, "quotes": ["납품은 11월 20일로 확정되었습니다."]}],
    "new_query": "",
}
EMPTY = {"candidates": [], "new_query": "납품 일정"}


def find(deps, ledger=None, **kwargs):
    return evidence.find_evidence(
        "납품일?",
        deps=deps,
        ledger=ledger if ledger is not None else Ledger(),
        budget=Budget(),
        check_cancel=lambda: None,
        **kwargs,
    )


def test_relevant_candidates_become_evidence():
    deps, ledger = setup(GOOD), Ledger()
    result = find(deps, ledger, variants=["납기"])
    assert result.evidence == (1,) and ledger.get(1).text == "납품은 11월 20일로 확정되었습니다."
    assert ledger.research_used == 0
    query, args = deps.search.calls[0]
    assert query == "납품일?" and args["limit"] == 8 and args["ready_wait"] == 15
    assert args["variants"] == ("납기",)
    assert [c[0] for c in deps.llm.calls] == ["qa_evidence"]


def _with_thread_candidates(deps, visible, order):
    mails = {mid: replace(row(mid), thread_id=mid) for mid in order}
    deps.read.mails.update({mid: MailText(mails[mid], (), BODY, ()) for mid in visible})
    deps.search.outcomes[0] = replace(
        deps.search.outcomes[0],
        threads=tuple(
            RelatedThread(mid, f"스레드 후보 {mid}", None, 1, mails[mid], "similar", f"카드 안내 {mid}")
            for mid in order
        ),
    )


def test_find_evidence_appends_other_thread_candidates_without_model_calls():
    deps, ledger = setup(GOOD), Ledger()
    _with_thread_candidates(deps, (12, 13, 14, 15, 16), (12, 13, 14, 15, 16))
    text = Executor(deps, ledger, Budget(), lambda: None).execute(tool("find_evidence", query="납품일?"))

    evidence_text, thread_text = text.split("\n다른 스레드 후보:\n")
    assert "납품은 11월 20일로 확정되었습니다." in evidence_text
    assert "다시 검색 사용: 0" in evidence_text
    assert "스레드 후보 12 | 기간 " in thread_text and "1통 | 마지막 [2] (메일 번호 12)" in thread_text
    assert "카드 요약(안내용): 카드 안내 12" in thread_text
    assert [ledger.get(n).mail_id for n in (2, 3, 4)] == [12, 13, 14]
    assert all(ledger.get(n).kind == "meta" and not ledger.get(n).text for n in (2, 3, 4))
    assert "스레드 후보 15" not in thread_text and "스레드 후보 16" not in thread_text
    assert [c[0] for c in deps.llm.calls] == ["qa_evidence"]
    assert len(deps.search.calls) == 1


def test_thread_candidates_skip_threads_of_relevant_candidates_and_non_target_mails():
    deps, ledger = setup(GOOD), Ledger()
    _with_thread_candidates(deps, (1, 3), (1, 2, 3))
    result = find(deps, ledger)

    assert [thread.thread_id for thread in result.threads] == [3]
    assert ledger.get(1).kind == "passage"


def test_quote_not_in_passage_dropped_and_candidate_irrelevant():
    bad = {"candidates": [{"n": 1, "relevant": True, "quotes": ["납품은 11월 21일로 확정되었습니다."]}]}
    deps, ledger = setup(bad), Ledger()
    ledger.research_used = 2
    assert find(deps, ledger).evidence == () and ledger.numbers == frozenset()


def test_no_relevant_rewrites_then_relaxes_filters():
    deps = setup(EMPTY, EMPTY, GOOD, outcomes=[setup().search.outcomes[0]] * 3)
    ledger = Ledger()
    assert find(deps, ledger, date_from="2026-11-01", people=["김"]).evidence == (1,)
    assert ledger.research_used == 2
    assert [q for q, _ in deps.search.calls] == ["납품일?", "납품 일정", "납품 일정"]
    assert deps.search.calls[1][1]["people"] == ("김",)
    assert deps.search.calls[2][1]["date_from"] is None
    assert deps.search.calls[2][1]["people"] == ()


def test_without_filters_rewrites_then_explores_okf():
    deps = setup(
        EMPTY, EMPTY, tool("report", quotes=[], note="없음"), outcomes=[SearchOutcome((), False)] * 2
    )
    ledger = Ledger()
    result = find(deps, ledger)
    assert result.evidence == () and ledger.research_used == 2
    assert [c[0] for c in deps.llm.calls] == ["qa_evidence", "qa_evidence", "qa_reader"]
    assert "메일" in str(deps.llm.calls[-1][1])


def test_research_budget_shared_across_calls():
    deps = setup(EMPTY, EMPTY, GOOD, EMPTY, outcomes=[setup().search.outcomes[0]] * 4)
    ledger = Ledger()
    find(deps, ledger, date_from="2026-11-01")
    assert find(deps, ledger).evidence == () and ledger.research_used == 2
    assert len(deps.search.calls) == 4


def test_keyword_only_flag_propagates():
    deps = setup(GOOD, outcomes=[SearchOutcome(setup().search.outcomes[0].candidates, True)])
    assert find(deps).notices == ("keyword_only",)


def test_images_of_relevant_mails_max_three():
    from dataclasses import replace

    deps = setup(GOOD)
    deps.read.mails[1] = replace(
        deps.read.mails[1],
        files=tuple(FileRef(str(n), None, None, "image", True, f"그림 {n}") for n in range(5)),
    )
    ledger = Ledger()
    result = find(deps, ledger)
    assert len(result.images) == 3
    assert [ledger.image(n).blob_hash for n in result.images] == ["0", "1", "2"]


@pytest.mark.parametrize(
    "response",
    [
        LlmResult("깨짐", 1, "fake", "fake"),
        {"candidates": "잘못됨"},
        LlmResult("", 1, "fake", "fake", status="failed"),
    ],
)
def test_grader_invalid_reply_means_no_evidence_without_research(response):
    deps, ledger = setup(response), Ledger()
    assert find(deps, ledger).evidence == () and ledger.research_used == 0
    assert len(deps.search.calls) == 1


def test_llm_unavailable_propagates():
    with pytest.raises(LlmUnavailable):
        find(setup(LlmUnavailable("private")))


def test_cancel_between_steps():
    deps, ledger = setup(GOOD), Ledger()
    cancelled = False

    def check():
        if cancelled:
            raise InterruptedError

    def cancel():
        nonlocal cancelled
        cancelled = True

    deps.llm.after_call = cancel
    with pytest.raises(InterruptedError):
        evidence.find_evidence(BODY, deps=deps, ledger=ledger, budget=Budget(), check_cancel=check)
    assert ledger.numbers == frozenset()


def test_malformed_candidate_does_not_spend_research():
    deps = setup({"candidates": [{"n": 1, "relevant": "true", "quotes": []}], "new_query": "다른 검색"})
    ledger = Ledger()
    assert find(deps, ledger).evidence == ()
    assert ledger.research_used == 0


def test_long_passages_fit_grader_context():
    from dataclasses import replace

    original = setup().search.outcomes[0].candidates[0]
    outcome = SearchOutcome(tuple(replace(original, text=BODY * 1000) for _ in range(8)), False)
    deps = setup({"candidates": []}, outcomes=[outcome], input_chars=4000)
    ledger = Ledger()
    ledger.research_used = 2
    find(deps, ledger)
    assert len(deps.llm.calls[0][1][0].text) < 4000


def test_json_escaping_is_included_in_context_budget():
    from dataclasses import replace

    original = setup().search.outcomes[0].candidates[0]
    outcome = SearchOutcome(tuple(replace(original, text='"\\\n' * 10000) for _ in range(8)), False)
    deps = setup({"candidates": []}, outcomes=[outcome], input_chars=4000)
    ledger = Ledger()
    ledger.research_used = 2
    find(deps, ledger)
    assert len(deps.llm.calls[0][1][0].text) + 500 <= 4000


@pytest.mark.skipif(LOCAL_DISABLED, reason="로컬 LLM 옵트인")
def test_local_grader_marks_obvious_passage(tmp_path):
    deps, ledger = local_deps(tmp_path), Ledger()
    ledger.research_used = 2
    result = evidence.find_evidence(
        "납품은 언제로 확정되었나요?",
        deps=deps,
        ledger=ledger,
        budget=Budget(time_limit_s=180),
        check_cancel=lambda: None,
    )
    assert result.evidence and "11월20일" in ledger.get(result.evidence[0]).text.replace(" ", "")
