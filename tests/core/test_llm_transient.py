"""일시 실패 재전송은 응답 검증 횟수와 별개이며 전체 시간 예산을 지킨다."""

import json
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage
from ollama import ResponseError

from mailmgr.app.assembly import open_store
from mailmgr.core.jobs import JobInterrupted
from mailmgr.core.jobs.interrupt import background_work
from mailmgr.core.llm import DataClass, LlmUnavailable, load_stage, save_stage
from mailmgr.core.llm import gateway as gateway_module

from .test_llm_rate_limit import Clock, Factory, TooMany, gateway


def test_transient_failure_retries_then_succeeds(tmp_path: Path) -> None:
    clock = Clock()
    factory = Factory(clock, [TimeoutError(), AIMessage("ok")])
    gw = gateway(tmp_path, clock, None, factory)
    with closing(open_store(tmp_path)) as store:
        result = gw.invoke(store.writer, "triage", [], DataClass.PUBLIC)
        assert result.status == "done" and result.attempts == 1
        rows = store.writer.execute(
            "SELECT status, error, attempt, params FROM ai_run ORDER BY id"
        ).fetchall()
        assert [tuple(row)[:3] for row in rows] == [("failed", "TimeoutError", 1), ("done", None, 1)]
        assert [json.loads(row["params"])["resend"] for row in rows] == [0, 1]
    assert factory.sent == pytest.approx([0, 5])
    assert sum(clock.sleeps) == pytest.approx(5)
    assert max(clock.sleeps) <= 0.1


def test_three_transient_failures_raise_unavailable_with_runs(tmp_path: Path) -> None:
    clock = Clock()
    factory = Factory(clock, [ConnectionError()] * 3)
    gw = gateway(tmp_path, clock, None, factory)
    with closing(open_store(tmp_path)) as store:
        with pytest.raises(LlmUnavailable) as caught:
            gw.invoke(store.writer, "triage", [], DataClass.PUBLIC)
        assert len(caught.value.runs) == 3
        assert store.writer.execute("SELECT count(*) FROM ai_run WHERE status='failed'").fetchone()[0] == 3
    assert factory.sent == pytest.approx([0, 5, 20])


def test_input_aborted_5xx_is_not_retried(tmp_path: Path) -> None:
    clock = Clock()
    factory = Factory(clock, [ResponseError("token repeat limit", status_code=500)] * 3)
    gw = gateway(tmp_path, clock, None, factory)
    save_stage(gw.config, replace(load_stage(gw.config, "triage"), retries=0))
    with closing(open_store(tmp_path)) as store:
        result = gw.invoke(store.writer, "triage", [], DataClass.PUBLIC)
        assert result.status == "failed"
    assert factory.sent == [0] and clock.sleeps == []


def test_interactive_skips_retry_when_budget_too_short(tmp_path: Path) -> None:
    clock = Clock()
    factory = Factory(clock, [ConnectionError()])
    gw = gateway(tmp_path, clock, None, factory)
    with closing(open_store(tmp_path)) as store, pytest.raises(LlmUnavailable):
        gw.invoke(store.writer, "triage", [], DataClass.PUBLIC, wait_limit=9)
    assert factory.sent == [0] and clock.sleeps == []


def test_clipped_timeout_raises_budget_exhausted(tmp_path: Path) -> None:
    clock = Clock()
    factory = Factory(clock, [TimeoutError()])
    gw = gateway(tmp_path, clock, None, factory)
    with closing(open_store(tmp_path)) as store:
        with pytest.raises(LlmUnavailable) as caught:
            gw.invoke(store.writer, "triage", [], DataClass.PUBLIC, wait_limit=20)
        assert type(caught.value).__name__ == "BudgetExhausted"
        assert len(caught.value.runs) == 1
    assert factory.timeouts == [20] and factory.sent == [0] and clock.sleeps == []


def test_validation_retries_counted_separately_from_transient(tmp_path: Path) -> None:
    clock = Clock()
    factory = Factory(clock, [TimeoutError(), AIMessage(""), AIMessage(""), AIMessage("ok")])
    gw = gateway(tmp_path, clock, None, factory)
    with closing(open_store(tmp_path)) as store:
        result = gw.invoke(store.writer, "triage", [], DataClass.PUBLIC)
        assert (result.status, result.attempts) == ("done", 3)
        assert [r[0] for r in store.writer.execute("SELECT attempt FROM ai_run ORDER BY id")] == [1, 1, 2, 3]
    assert factory.sent == pytest.approx([0, 5, 5, 5])


def test_transient_wait_obeys_stop_grace(tmp_path: Path) -> None:
    clock = Clock()
    factory = Factory(clock, [ConnectionError()])
    gw = gateway(tmp_path, clock, None, factory)
    with (
        closing(open_store(tmp_path)) as store,
        background_work(lambda: bool(factory.sent)),
        pytest.raises(JobInterrupted),
    ):
        gw.invoke(store.writer, "triage", [], DataClass.PUBLIC)
    assert len(factory.sent) == 1 and clock.now < 5


def test_transient_retry_uses_deadline_shifted_by_server_wait(tmp_path: Path) -> None:
    clock = Clock()
    factory = Factory(clock, [TooMany("60"), ConnectionError(), AIMessage("ok")])
    gw = gateway(tmp_path, clock, None, factory)
    with closing(open_store(tmp_path)) as store:
        assert (
            gw.invoke(store.writer, "triage", [], DataClass.PUBLIC, wait_limit=12, server_wait=True).status
            == "done"
        )
    assert factory.sent == pytest.approx([0, 60, 65])
    assert factory.timeouts == pytest.approx([12, 12, 7])


def test_connection_test_does_not_retry_transient_failure(tmp_path: Path) -> None:
    clock = Clock()
    factory = Factory(clock, [ConnectionError()])
    gw = gateway(tmp_path, clock, None, factory)
    ok, _, _ = gw.test_endpoint(gateway_module.load_endpoint(gw.config, "ollama"), "fake")
    assert not ok and factory.sent == [0] and clock.sleeps == []
