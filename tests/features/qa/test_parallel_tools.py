from contextlib import contextmanager
from dataclasses import replace
from threading import Barrier, Event, current_thread

import pytest

from mailmgr.core.llm.gateway import _evaluation_thread
from mailmgr.features.qa import tools
from mailmgr.features.qa.domain.ledger import Ledger
from mailmgr.features.qa.domain.limits import Budget
from mailmgr.features.qa.graph import run
from mailmgr.features.qa.ports import Candidate, Deps, MailText, SearchOutcome, TokenUsage
from mailmgr.features.qa.runner import question_cancelled
from mailmgr.features.qa.tools import Executor

from .fakes import FakeLlm, FakeRead, RoutedLlm, RoutedSearch, row, signed, tool

QUERIES = {
    "납품": "납품일은 11월 20일입니다.",
    "단가": "단가는 5만 원입니다.",
    "검수": "검수는 월요일입니다.",
}


def make_executor(*, parallel=True, overrides=None, check_cancel=lambda: None, clock=lambda: 0.0):
    search = RoutedSearch(
        {
            query: SearchOutcome((Candidate(row(n), "mail", "mail_body", None, None, text),), False)
            for n, (query, text) in enumerate(QUERIES.items(), 1)
        }
    )
    routes = {
        f"qa_semantic_search:{query}": [{"quotes": [{"source": 1, "quote": text}]}]
        for query, text in QUERIES.items()
    }
    routes.update({f"qa_semantic_search:{query}": [answer] for query, answer in (overrides or {}).items()})
    read = FakeRead()
    read.mails = {n: MailText(row(n), (), text, ()) for n, text in enumerate(QUERIES.values(), 1)}
    deps = Deps(read, search, RoutedLlm(routes, []))
    return Executor(deps, Ledger(), Budget(clock=clock), check_cancel, parallel=parallel)


def searches(*queries):
    return [tool("semantic_search", query=query) for query in queries]


def test_parallel_subagent_activity_stays_with_each_call():
    executor = make_executor(
        overrides={
            query: {"note": f"{query} 근거 확인", "quotes": [{"source": 1, "quote": text}]}
            for query, text in QUERIES.items()
        }
    )
    events = []
    observed = []
    executor.deps = replace(executor.deps, activity=events.append, observe_activity_mails=observed.extend)
    calls = signed(*searches("납품", "단가")).tool_calls

    executor.execute_batch(calls)

    for call in calls:
        steps = [item for item in events if item.get("parent_id") == call.id]
        assert [(item["name"], item["status"]) for item in steps if item["type"] == "subagent_step"] == [
            ("search_evidence", "running"),
            ("search_evidence", "done"),
            ("grade_evidence", "running"),
            ("grade_evidence", "done"),
        ]
        assert steps[0]["args"]["query"] == call.args["query"]
        assert "mail_body" not in str(steps)
        assert steps[-1]["summary"] == {"evidence_count": 1}
    assert sorted(observed) == [1, 2]


def test_parallel_subagents_keep_tokens_apart():
    barrier = Barrier(2, timeout=5)
    events = []
    deps = make_executor().deps
    amounts = {"납품": 10, "단가": 200}

    @contextmanager
    def worker():
        call_id = tools.batch_call_id.get()
        query = next(e["args"]["query"] for e in events if e["type"] == "tool_start" and e["id"] == call_id)
        llm = FakeLlm(
            {"quotes": [{"source": 1, "quote": "정확하지 않은 인용"}]},
            {"quotes": [{"source": 1, "quote": QUERIES[query]}]},
            per_call=TokenUsage(amounts[query], 0, 2),
            context_limit=8192,
        )
        barrier.wait()
        yield replace(deps, llm=llm)

    main = FakeLlm(signed(*searches("납품", "단가")), tool("submit_answer", answer="", not_found=[]))
    run("질문", deps=replace(deps, llm=main, subagent_scope=worker), event=events.append, parallel=True)
    queries = {e["id"]: e["args"]["query"] for e in events if e["type"] == "tool_start"}
    assert {queries[e["id"]]: e.get("tokens") for e in events if e["type"] == "tool_end"} == {
        "납품": {"input": 20, "cached_input": 0, "output": 4},
        "단가": {"input": 400, "cached_input": 0, "output": 4},
    }


def test_batch_runs_subagents_concurrently(monkeypatch):
    executor = make_executor()
    barrier = Barrier(2, timeout=5)
    original = executor.deps.search.search

    def search(query, **kwargs):
        barrier.wait()
        return original(query, **kwargs)

    monkeypatch.setattr(executor.deps.search, "search", search)
    results = executor.execute_batch(searches("납품", "단가"))
    assert [result.status for result in results] == ["done", "done"]
    assert all(QUERIES[q] in result.text for q, result in zip(("납품", "단가"), results, strict=True))


def test_parallel_research_counts_all_search_retries(monkeypatch):
    executor = make_executor()
    executor.evidence_mode = "direct"
    first_searches = Barrier(3, timeout=5)
    original = executor.deps.search.search

    def search(query, **kwargs):
        if kwargs["date_from"] is not None:
            first_searches.wait()
            return SearchOutcome((), False)
        return original(query, **kwargs)

    monkeypatch.setattr(executor.deps.search, "search", search)
    calls = [tool("semantic_search", query=query, period="2026-11-01") for query in QUERIES]
    results = executor.execute_batch(calls)

    assert all(text in result.text for text, result in zip(QUERIES.values(), results, strict=True))
    assert executor.ledger.research_used == 3


def test_batch_numbers_follow_call_order_not_finish_order(monkeypatch):
    executor = make_executor()
    serial = make_executor(parallel=False)
    calls = searches("납품", "단가")
    expected = [serial.execute(call) for call in calls]
    finished = Event()
    original = tools.semantic_search

    def search(query, **kwargs):
        if query == "납품":
            assert finished.wait(timeout=5)
        result = original(query, **kwargs)
        if query == "단가":
            finished.set()
        return result

    monkeypatch.setattr(tools, "semantic_search", search)
    results = executor.execute_batch(calls)
    assert [result.text for result in results] == expected
    assert "[1]" in results[0].text and "[2]" in results[1].text


def test_batch_one_failure_keeps_others():
    executor = make_executor(overrides={"단가": RuntimeError("test")})
    first, failed, last = executor.execute_batch(searches("납품", "단가", "검수"))
    assert first.status == last.status == "done"
    assert failed.status == "failed" and "도구 실행에 실패했습니다" in failed.text
    assert "[1]" in first.text and QUERIES["납품"] in first.text
    assert "[2]" in last.text and QUERIES["검수"] in last.text
    assert executor.ledger.numbers == {1, 2}


def test_batch_exhausted_timeout_keeps_completed_call(monkeypatch):
    elapsed = 0.0
    first_finished = Event()
    executor = make_executor(clock=lambda: elapsed)
    original = tools.semantic_search

    def search(query, **kwargs):
        nonlocal elapsed
        if query == "단가":
            assert first_finished.wait(timeout=5)
            elapsed = 300.0
            raise TimeoutError("test")
        result = original(query, **kwargs)
        first_finished.set()
        return result

    monkeypatch.setattr(tools, "semantic_search", search)
    first, failed = executor.execute_batch(searches("납품", "단가"))
    assert first.status == "done" and "[1]" in first.text
    assert failed.status == "failed" and "실행 시간 한도에 도달했습니다" in failed.text


def test_batch_cancel_propagates_after_all_workers(monkeypatch):
    owner = current_thread()
    cancelling = Event()
    finished = Event()
    ready = Barrier(2, timeout=5)
    cancelling_worker = None

    def check_cancel():
        if current_thread() is cancelling_worker and cancelling.is_set():
            raise InterruptedError("서브 에이전트 중지")

    executor = make_executor(check_cancel=check_cancel)
    original = tools.semantic_search
    cancelled_token = question_cancelled.set(cancelling.is_set)
    evaluation_token = _evaluation_thread.set(owner)
    cancelled = question_cancelled.get()

    def search(query, **kwargs):
        nonlocal cancelling_worker
        assert current_thread() is not owner
        assert question_cancelled.get() is cancelled
        assert _evaluation_thread.get() is owner
        ready.wait()
        if query == "단가":
            cancelling_worker = current_thread()
            cancelling.set()
            kwargs["check_cancel"]()
        assert cancelling.wait(timeout=5)
        try:
            return original(query, **kwargs)
        finally:
            finished.set()

    monkeypatch.setattr(tools, "semantic_search", search)
    try:
        with pytest.raises(InterruptedError, match="서브 에이전트 중지"):
            executor.execute_batch(searches("납품", "단가"))
    finally:
        question_cancelled.reset(cancelled_token)
        _evaluation_thread.reset(evaluation_token)
    assert finished.is_set()
    assert executor.ledger.numbers == set()
    assert executor.steps == []


def test_batch_same_response_duplicate_not_run():
    executor = make_executor()
    first, second = executor.execute_batch(searches("납품", " 납품 "))
    assert "[1]" in first.text and "[1]" in second.text
    assert "같은 응답의 앞 호출과 같은 조건" in second.text
    assert [q for q, _ in executor.deps.search.calls] == ["납품"]
    assert executor.steps[1]["repeated"] is True
    assert "parallel" not in executor.steps[1]


def test_batch_mixed_tools_numbers_main_first():
    executor = make_executor()
    first, second, third = executor.execute_batch(
        [*searches("납품"), tool("list_mails", group_by="sender"), *searches("단가")]
    )
    assert "[2]" in first.text and "[1]" in second.text and "[3]" in third.text
    assert executor.ledger.get(1).kind == "query"


def test_batch_steps_mark_parallel():
    executor = make_executor()
    executor.execute_batch([*searches("납품"), tool("list_mails"), *searches("단가")])
    assert [s["tool"] for s in executor.steps] == ["semantic_search", "list_mails", "semantic_search"]
    for step in (executor.steps[0], executor.steps[2]):
        assert step["parallel"] is True
        assert step["started_s"] == step["ended_s"] == 0.0
    assert not ({"parallel", "started_s", "ended_s"} & executor.steps[1].keys())


def test_batch_sequential_when_off():
    executor, serial = make_executor(parallel=False), make_executor(parallel=False)
    calls = [*searches("납품"), tool("list_mails"), *searches("단가")]
    expected = [serial.execute(call) for call in calls]
    assert [result.text for result in executor.execute_batch(calls)] == expected
    assert executor.steps == serial.steps and all("parallel" not in step for step in executor.steps)
