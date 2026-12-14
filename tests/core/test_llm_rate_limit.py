"""가짜 시계·가짜 모델만 쓰는 RPM·429·중단 회귀 시험."""

from __future__ import annotations

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime
from email.utils import format_datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, HumanMessage

from mailmgr.app.assembly import open_store
from mailmgr.core.config import ConfigStore, default_config_store
from mailmgr.core.jobs import STOP_GRACE_SECONDS, JobInterrupted, call_with_stop
from mailmgr.core.jobs.interrupt import background_work
from mailmgr.core.jobs.wait import job_wait, rate_waits
from mailmgr.core.llm import (
    LlmGateway,
    MemoryCredentialStore,
    RateLimited,
    load_endpoint,
    save_endpoint,
)
from mailmgr.core.llm.rate_limit import RateLimiter, RateStats, retry_after


class Clock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds

    def limiter(self) -> RateLimiter:
        return RateLimiter(clock=self.clock, sleep=self.sleep, wall_clock=lambda: 2_000_000_000 + self.now)


class TooMany(Exception):
    status_code = 429

    def __init__(self, after: str | None = None) -> None:
        super().__init__("must-not-log-mail-or-key")
        self.response = SimpleNamespace(headers={"Retry-After": after} if after is not None else {})


class Factory:
    def __init__(self, clock: Clock, replies: list[AIMessage | Exception] | None = None) -> None:
        self.clock = clock
        self.sent: list[float] = []
        self.timeouts: list[float] = []
        self.replies = replies or []

    def __call__(self, ep: Any, st: Any, key: Any) -> BaseChatModel:
        factory = self

        class Model(GenericFakeChatModel):
            def invoke(self, input: Any, *args: Any, **kwargs: Any) -> AIMessage:
                factory.sent.append(factory.clock.now)
                factory.timeouts.append(st.timeout)
                value = factory.replies.pop(0) if factory.replies else AIMessage("ok")
                if isinstance(value, Exception):
                    raise value
                return value

            async def ainvoke(self, input: Any, *args: Any, **kwargs: Any) -> AIMessage:
                # 연결 시험은 끊을 수 있게 비동기로 부른다.
                return self.invoke(input)

        return Model(messages=iter([]))


def gateway(tmp_path: Path, clock: Clock, rpm: int | None, factory: Factory) -> LlmGateway:
    config = default_config_store()
    save_endpoint(config, replace(load_endpoint(config, "ollama"), rpm=rpm))
    return LlmGateway(MemoryCredentialStore(), factory, config=config, rate_limiter=clock.limiter())


def test_five_rpm_twelve_background_requests_all_succeed(tmp_path: Path) -> None:
    clock = Clock()
    factory = Factory(clock)
    gw = gateway(tmp_path, clock, 5, factory)
    with closing(open_store(tmp_path)) as store:
        with background_work():
            results = [gw.invoke(store.writer, "triage", [HumanMessage("synthetic")]) for _ in range(12)]
        assert all(result.status == "done" for result in results)
        assert len(factory.sent) == 12 and factory.sent[-1] == pytest.approx(120)
        for end in factory.sent:
            assert sum(end - 60 < stamp <= end for stamp in factory.sent) <= 5
        assert store.writer.execute("SELECT COUNT(*) FROM ai_run WHERE status!='done'").fetchone()[0] == 0
        assert store.writer.execute("SELECT COUNT(*) FROM job_failure").fetchone()[0] == 0


def test_unlimited_has_no_wait_and_enabling_counts_recent_sends(tmp_path: Path) -> None:
    clock = Clock()
    factory = Factory(clock)
    gw = gateway(tmp_path, clock, None, factory)
    with closing(open_store(tmp_path)) as store:
        for _ in range(12):
            gw.invoke(store.writer, "triage", [])
        assert clock.sleeps == [] and factory.sent == [0] * 12
        save_endpoint(gw.config, replace(load_endpoint(gw.config, "ollama"), rpm=5))
        with pytest.raises(RateLimited):
            gw.invoke(store.writer, "triage", [], wait_limit=8)
        assert clock.sleeps == []


def test_global_limiter_shares_gateway_objects_models_stages_and_tests(tmp_path: Path) -> None:
    clock = Clock()
    factory = Factory(clock)
    gw = gateway(tmp_path, clock, 2, factory)
    other = LlmGateway(
        MemoryCredentialStore(),
        factory,
        lambda *_: ["fake"],
        config=gw.config,
        rate_limiter=gw.rate_limiter,
    )
    with closing(open_store(tmp_path)) as store:
        gw.invoke(store.writer, "triage", [])
        other.invoke(store.writer, "image_summary", [])
        assert other.test_endpoint(load_endpoint(gw.config, "ollama"), "different")[0]
        assert factory.sent == [0, 0, 60]
        assert other.list_models(load_endpoint(gw.config, "ollama")) == ["fake"]
        other.invoke(store.writer, "triage", [])
        assert factory.sent[-1] == 120
    # 다른 설정 폴더와 다른 연결 이름은 서로 한도를 공유하지 않는다.
    other_config = ConfigStore(tmp_path / "separate")
    independent = LlmGateway(
        MemoryCredentialStore(), factory, config=other_config, rate_limiter=gw.rate_limiter
    )
    ep = replace(load_endpoint(gw.config, "ollama"), name="other", rpm=1)
    assert other.test_endpoint(ep, "fake")[0]
    assert independent.test_endpoint(replace(ep, name="ollama"), "fake")[0]
    assert clock.now == 120


def test_default_gateway_uses_process_shared_limiter(tmp_path: Path) -> None:
    first = LlmGateway(MemoryCredentialStore())
    second = LlmGateway(MemoryCredentialStore())
    assert first.rate_limiter is second.rate_limiter


def test_interactive_full_window_skips_immediately_and_short_wait_fits_timeout(tmp_path: Path) -> None:
    clock = Clock()
    factory = Factory(clock)
    gw = gateway(tmp_path, clock, 1, factory)
    with closing(open_store(tmp_path)) as store:
        gw.invoke(store.writer, "query_rewrite", [])
        with pytest.raises(RateLimited, match="요청 한도"):
            gw.invoke(store.writer, "query_rewrite", [], wait_limit=8)
        assert clock.now == 0 and clock.sleeps == [] and len(factory.sent) == 1
        clock.now = 59
        result = gw.invoke(store.writer, "query_rewrite", [], wait_limit=8)
        assert result.status == "done" and clock.now == 60
        assert factory.timeouts[-1] == pytest.approx(7)


@pytest.mark.parametrize("after,expected", [("3", 3), (None, 60), ("invalid", 60), ("date", 4)])
def test_429_retry_after_waits_without_attempt_or_item_failure(
    tmp_path: Path, after: str | None, expected: float
) -> None:
    clock = Clock()
    if after == "date":
        after = format_datetime(datetime.fromtimestamp(2_000_000_004, UTC), usegmt=True)
    factory = Factory(clock, [TooMany(after), AIMessage("ok")])
    gw = gateway(tmp_path, clock, 5, factory)
    with closing(open_store(tmp_path)) as store:
        result = gw.invoke(store.writer, "triage", [])
        assert result.status == "done" and result.attempts == 1
        assert factory.sent == pytest.approx([0, expected])
        rows = store.writer.execute("SELECT status,params FROM ai_run").fetchall()
        assert len(rows) == 1 and rows[0]["status"] == "done"
        params = json.loads(rows[0]["params"])
        assert params["http_429_count"] == 1
        assert params["waited_seconds"] == pytest.approx(expected)
        assert "must-not-log" not in str(rows[0]["params"])
        assert store.writer.execute("SELECT COUNT(*) FROM job_failure").fetchone()[0] == 0


def test_interactive_429_only_retries_once_and_respects_budget(tmp_path: Path) -> None:
    clock = Clock()
    factory = Factory(clock, [TooMany("1"), TooMany("1"), AIMessage("unexpected")])
    gw = gateway(tmp_path, clock, 5, factory)
    with closing(open_store(tmp_path)) as store:
        with pytest.raises(RateLimited):
            gw.invoke(store.writer, "query_rewrite", [], wait_limit=8)
        assert factory.sent == pytest.approx([0, 1])
        # 실제로 보낸 시도이므로 한 줄로 남긴다(429 횟수는 params에).
        rows = store.writer.execute("SELECT status, error, params FROM ai_run").fetchall()
        assert [(r[0], r[1], json.loads(r[2])["http_429_count"]) for r in rows] == [
            ("failed", "RateLimited", 2)
        ]
    clock2 = Clock()
    factory2 = Factory(clock2, [TooMany("9")])
    gw2 = gateway(tmp_path, clock2, 5, factory2)
    with closing(open_store(tmp_path)) as store, pytest.raises(RateLimited):
        gw2.invoke(store.writer, "query_rewrite", [], wait_limit=8)
    assert clock2.sleeps == [] and factory2.sent == [0]


def test_interactive_429_success_within_budget(tmp_path: Path) -> None:
    clock = Clock()
    factory = Factory(clock, [TooMany("2"), AIMessage("ok")])
    gw = gateway(tmp_path, clock, 5, factory)
    with closing(open_store(tmp_path)) as store:
        result = gw.invoke(store.writer, "query_rewrite", [], wait_limit=8)
        assert result.status == "done" and result.attempts == 1
        assert factory.timeouts[-1] == pytest.approx(6)


def test_server_wait_retries_after_a_minute_and_excludes_it_from_deadline() -> None:
    clock = Clock()
    limiter = clock.limiter()
    replies: list[Exception | str] = [TooMany(), TooMany(), "ok"]
    remaining: list[float | None] = []

    def send(left: float | None) -> str:
        remaining.append(left)
        clock.now += 2  # 서버가 429를 주기까지 걸린 시간도 서버 대기다
        value = replies.pop(0)
        if isinstance(value, Exception):
            raise value
        return value

    assert limiter.call(("config", "c"), 30, send, deadline=clock.now + 8, server_wait=True) == "ok"
    # 429마다 (응답 2초 + 60초)를 막고, 마감은 그만큼 미뤄 매번 8초가 그대로 남는다.
    assert remaining == pytest.approx([8, 8, 8])
    assert limiter.server_delay() == pytest.approx(124)
    assert limiter.server_delay(thread=threading.current_thread()) == pytest.approx(124)


def test_server_wait_gives_up_after_five_retries() -> None:
    clock = Clock()
    limiter = clock.limiter()
    sent: list[float] = []

    def blocked(_: float | None) -> str:
        sent.append(clock.now)
        raise TooMany("3")

    with pytest.raises(RateLimited):
        limiter.call(("config", "c"), None, blocked, deadline=clock.now + 8, server_wait=True)
    assert sent == pytest.approx([0, 3, 6, 9, 12, 15])


def test_server_wait_does_not_excuse_own_rpm_window() -> None:
    clock = Clock()
    limiter = clock.limiter()
    key = ("config", "c")
    limiter.call(key, 1, lambda _: "first")
    with pytest.raises(RateLimited):
        limiter.call(key, 1, lambda _: "must not send", deadline=clock.now + 8, server_wait=True)
    assert limiter.server_delay() == 0


def test_gateway_server_wait_keeps_model_timeout_budget(tmp_path: Path) -> None:
    clock = Clock()
    factory = Factory(clock, [TooMany(), AIMessage("ok")])
    gw = gateway(tmp_path, clock, 5, factory)
    with closing(open_store(tmp_path)) as store:
        result = gw.invoke(store.writer, "query_rewrite", [], wait_limit=8, server_wait=True)
        assert result.status == "done"
        assert factory.sent == pytest.approx([0, 60])
        assert factory.timeouts[-1] == pytest.approx(8)


def test_wait_stop_obeys_grace_without_sending_and_clears_status(tmp_path: Path) -> None:
    clock = Clock()
    limiter = clock.limiter()
    key = ("config", "connection")
    limiter.call(key, 1, lambda _: "ok")
    with job_wait(tmp_path, 42), background_work(lambda: True):

        def status(seconds: float | None) -> None:
            if seconds is not None:
                assert rate_waits(tmp_path)[42] >= 55

        with pytest.raises(JobInterrupted):
            limiter.call(key, 1, lambda _: pytest.fail("멈춘 요청을 보내면 안 됨"), notify=status)
        assert STOP_GRACE_SECONDS <= clock.now < 5
        assert rate_waits(tmp_path) == {}
    assert rate_waits(tmp_path) == {}


def test_stop_withdrawal_continues_waiting() -> None:
    clock = Clock()
    limiter = clock.limiter()
    key = ("config", "connection")
    limiter.call(key, 1, lambda _: "first")
    with background_work(lambda: clock.now < 1):
        assert limiter.call(key, 1, lambda _: "second") == "second"
    assert clock.now == 60


@pytest.mark.timing
def test_call_with_stop_propagates_progress_but_never_calls_owner_stop_in_helper(tmp_path: Path) -> None:
    owner = threading.get_ident()
    entered, request_stop, finished = threading.Event(), threading.Event(), threading.Event()
    limiter = RateLimiter()
    key = ("config", "connection")
    limiter.call(key, 1, lambda _: "first")

    def stop() -> bool:
        assert threading.get_ident() == owner
        return request_stop.is_set()

    def compute() -> str:
        try:
            return limiter.call(
                key,
                1,
                lambda _: pytest.fail("중지한 보조 스레드의 전송"),
                notify=lambda seconds: entered.set() if seconds else None,
            )
        finally:
            finished.set()

    def trigger() -> None:
        assert entered.wait(1)
        request_stop.set()

    threading.Thread(target=trigger, daemon=True).start()
    with job_wait(tmp_path, 1), background_work(stop):
        tick = time.monotonic()
        with pytest.raises(JobInterrupted):
            call_with_stop(compute, stop, grace=0.02, poll=0.01)
        assert time.monotonic() - tick < 0.5
        assert finished.wait(0.5)
    assert rate_waits(tmp_path) == {}


def test_atomic_concurrent_reservations() -> None:
    workers = 12
    window = 0.03
    now = 0.0
    waiting = 0
    key = ("config", "connection")
    phase = threading.Condition()
    sent: list[float] = []

    def sleep(_: float) -> None:
        nonlocal waiting
        with phase:
            tick = now
            waiting += 1
            phase.notify_all()
            assert phase.wait_for(lambda: now != tick, timeout=5)

    limiter = RateLimiter(window=window, clock=lambda: now, sleep=sleep)

    def call() -> None:
        def send(remaining: float | None) -> None:
            with phase:
                sent.append(now)
                phase.notify_all()

        limiter.call(key, 3, send)

    def all_waiting_or_sent() -> bool:
        return len(sent) + waiting == workers

    with ThreadPoolExecutor(max_workers=workers) as pool:
        calls = [pool.submit(call) for _ in range(workers)]
        for wave in range(1, 5):
            with phase:
                # 보냈거나 대기에 들어간 호출을 모두 확인한 뒤 다음 창으로 간다.
                assert phase.wait_for(all_waiting_or_sent, timeout=5)
                assert len(sent) == 3 * wave
                waiting = 0
                now = wave * window
                phase.notify_all()
        for pending in calls:
            pending.result()
    assert len(sent) == 12
    assert all(sent[index + 3] - sent[index] >= 0.025 for index in range(9))


@pytest.mark.parametrize("raw", ["NaN", "inf", "bad date"])
def test_invalid_retry_after(raw: str) -> None:
    assert retry_after(TooMany(raw), 2_000_000_000) is None


def test_429_cooldown_is_shared_with_other_callers() -> None:
    clock = Clock()
    limiter = clock.limiter()
    key = ("config", "connection")

    def blocked(_: float | None) -> str:
        raise TooMany("12")

    with pytest.raises(RateLimited):
        limiter.call(key, 5, blocked, deadline=clock.now + 8)
    assert clock.now == 0
    with pytest.raises(RateLimited):
        limiter.call(key, 5, lambda _: "must not send", deadline=clock.now + 8)
    stats = RateStats()
    assert limiter.call(key, 5, lambda _: "ok", stats=stats) == "ok"
    assert stats.waited_seconds == pytest.approx(12)


def test_rate_wait_log_contains_only_numbers(caplog: pytest.LogCaptureFixture) -> None:
    from mailmgr.app.log_formatter import SafeFormatter

    clock = Clock()
    limiter = clock.limiter()
    replies = [TooMany("1"), "ok"]

    def send(_: float | None) -> str:
        value = replies.pop(0)
        if isinstance(value, Exception):
            raise value
        return value

    with caplog.at_level("INFO", logger="mailmgr.core.llm.rate_limit"):
        assert limiter.call(("config", "connection"), 5, send) == "ok"
    record = next(
        record for record in caplog.records if getattr(record, "safe_event", None) == "llm_rate_wait"
    )
    value = json.loads(SafeFormatter().format(record))
    assert value["waited_seconds"] == 1 and value["http_429_count"] == 1
    assert "must-not-log" not in str(value) and "exception" not in value


def test_server_wait_counts_other_callers_429_block_as_server_wait() -> None:
    """다른 칸이 받은 429로 연결이 막힌 동안 함께 기다린 시간도 기다린 칸의 서버 대기다(2026-12-14)."""
    clock = Clock()
    limiter = clock.limiter()
    key = ("config", "c")
    other = threading.Thread(target=lambda: None)
    mine = threading.Thread(target=lambda: None)

    def blocked(_: float | None) -> str:
        raise TooMany("30")

    # 다른 칸: 429를 받아 연결 전체를 30초 막고, 그 칸은 그대로 포기한다.
    with pytest.raises(RateLimited):
        limiter.call(key, None, blocked, deadline=clock.now + 8, server_wait_thread=other)
    remaining: list[float | None] = []

    def send(left: float | None) -> str:
        remaining.append(left)
        return "ok"

    # 이 칸: 마감 10초인데 막힘이 30초다. 막힌 30초는 서버 대기라 마감이 그만큼 밀린다.
    assert (
        limiter.call(key, None, send, deadline=clock.now + 10, server_wait=True, server_wait_thread=mine)
        == "ok"
    )
    assert clock.now == pytest.approx(30)
    assert remaining == pytest.approx([10], abs=0.2)
    assert limiter.server_delay(thread=mine) == pytest.approx(30, abs=0.2)
    assert limiter.server_delay(thread=other) == 0


def test_server_wait_own_window_deadline_ends_as_budget_exhausted(tmp_path: Path) -> None:
    """우리 RPM 창 대기는 예산을 깎고, 보내기 전에 마감에 닿으면 남은 예산이 끝난 호출로 끝난다."""
    from mailmgr.core.llm.gateway import BudgetExhausted

    clock = Clock()
    factory = Factory(clock)
    gw = gateway(tmp_path, clock, 1, factory)
    with closing(open_store(tmp_path)) as store:
        gw.invoke(store.writer, "query_rewrite", [])
        with pytest.raises(BudgetExhausted):
            gw.invoke(store.writer, "query_rewrite", [], wait_limit=8, server_wait=True)
        assert len(factory.sent) == 1
        # 서버 대기를 기다리지 않는 호출은 지금처럼 요청 한도로 생략한다.
        with pytest.raises(RateLimited) as plain:
            gw.invoke(store.writer, "query_rewrite", [], wait_limit=8)
        assert not isinstance(plain.value, BudgetExhausted)
