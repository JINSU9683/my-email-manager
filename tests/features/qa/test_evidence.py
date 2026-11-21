from dataclasses import replace

import pytest

from mailmgr.app.qa_read import QaReader
from mailmgr.app.qa_search import QaSearch
from mailmgr.core.llm.gateway import LlmResult, LlmUnavailable
from mailmgr.core.store import Store
from mailmgr.features.qa import evidence
from mailmgr.features.qa.domain.ledger import Ledger
from mailmgr.features.qa.domain.limits import Budget
from mailmgr.features.qa.ports import FileRef, SearchOutcome
from mailmgr.features.qa.tools import Executor
from mailmgr.features.search.query import SearchService

from ..search.conftest import FakeEmbedding, add_mail, indexer, run_index
from ..search.test_thread_index import add_card
from .fakes import BODY, LOCAL_DISABLED, local_deps, setup, tool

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


def test_find_evidence_output_has_no_thread_candidates(qa_store: Store) -> None:
    with qa_store.batch() as conn:
        add_mail(conn, 1, body=BODY)
        add_mail(conn, 2, "record_only", body="별도 건의 검수 결과입니다.")
        add_card(conn, 20, (2,))
    embedding = FakeEmbedding()
    run_index(indexer(qa_store, embedding)[0])
    read = QaReader(qa_store.writer, qa_store.data_dir, qa_store.config)
    search = QaSearch(qa_store.writer, SearchService(embedding), read)
    deps = replace(setup(GOOD), read=read, search=search)
    ledger = Ledger()

    text = Executor(deps, ledger, Budget(), lambda: None).execute(tool("find_evidence", query="납품"))

    assert "납품은 11월 20일로 확정되었습니다." in text
    assert "다른 스레드 후보:" not in text
    assert ledger.numbers == {1}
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
    original = setup().search.outcomes[0].candidates[0]
    outcome = SearchOutcome(tuple(replace(original, text=BODY * 1000) for _ in range(8)), False)
    deps = setup({"candidates": []}, outcomes=[outcome], input_chars=4000)
    ledger = Ledger()
    ledger.research_used = 2
    find(deps, ledger)
    assert len(deps.llm.calls[0][1][0].text) < 4000


def test_json_escaping_is_included_in_context_budget():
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


def test_direct_returns_all_eight_chunks_and_images_without_grading():
    original = setup().search.outcomes[0].candidates[0]
    candidates = tuple(replace(original, text=f"chunk {n}\n" + "x" * 2500) for n in range(9))
    deps = setup(outcomes=[SearchOutcome(candidates, False)])
    deps.read.mails[1] = replace(
        deps.read.mails[1],
        files=tuple(FileRef(str(n), None, None, "image", True, f"image {n}") for n in range(5)),
    )
    ledger = Ledger()
    executor = Executor(deps, ledger, Budget(), lambda: None, evidence_mode="direct")
    result = executor.execute(tool("find_evidence", query="schedule"))
    for n, candidate in enumerate(candidates[:8], 1):
        entry = ledger.get(n)
        assert entry.kind == "chunk"
        assert entry.text == candidate.text[:2400]
        assert entry.part == "mail_body" and entry.owner_kind == "mail"
        assert f"[{n}] " in result and entry.text in result
    assert "chunk 8" not in result
    assert "image 2" in result and "image 3" not in result
    assert executor.steps[0]["mode"] == "direct"
    assert not deps.llm.calls
    assert len(deps.search.calls) == 1 and ledger.research_used == 0


def test_direct_relaxes_filters_at_most_once():
    empty = SearchOutcome((), False)
    deps = setup(outcomes=[empty, empty])
    ledger = Ledger()
    assert find(deps, ledger, people=["Kim"], evidence_mode="direct").evidence == ()
    assert [args["people"] for _, args in deps.search.calls] == [("Kim",), ()]
    assert deps.llm.calls == [] and ledger.research_used == 1


def test_direct_without_filters_falls_back_to_okf_once():
    deps = setup(tool("report", quotes=[], note="missing"), outcomes=[SearchOutcome((), False)])
    ledger = Ledger()
    assert find(deps, ledger, evidence_mode="direct").evidence == ()
    assert len(deps.search.calls) == 1 and ledger.research_used == 1
    assert [call[0] for call in deps.llm.calls] == ["qa_reader"]


def _evidence_payload(deps):
    import json

    (call,) = [c for c in deps.llm.calls if c[0] == "qa_evidence"]
    text = call[1][-1].text
    return json.loads(text[text.index("{") :])


def test_grader_gets_user_question_beside_search_query():
    deps = setup(GOOD)
    find(deps, user_question="이번 납품은 언제로 확정됐어?")
    payload = _evidence_payload(deps)
    assert payload["question"] == "납품일?"
    assert payload["user_question"] == "이번 납품은 언제로 확정됐어?"


def test_grader_without_user_question_keeps_old_payload():
    deps = setup(GOOD)
    find(deps)
    assert "user_question" not in _evidence_payload(deps)
