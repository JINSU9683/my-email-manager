"""프로세스 공용 연결별 미끄럼 창. 전송 직전 예약하고 대기는 잠금 밖에서 한다."""

from __future__ import annotations

import logging
import math
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC
from email.utils import parsedate_to_datetime
from threading import RLock, Thread, current_thread
from typing import Any
from weakref import WeakKeyDictionary

from mailmgr.core.jobs.interrupt import STOP_GRACE_SECONDS, JobInterrupted, abandoned_call, job_stop_requested
from mailmgr.core.jobs.wait import report_rate_wait
from mailmgr.core.llm.runs import KeepsRuns

WINDOW_SECONDS = 60.0
POLL_SECONDS = 0.1
# 서버 429를 기다리는 대화형 호출(질문 에이전트)의 재전송 상한과 Retry-After가 없을 때의 대기.
SERVER_WAIT_RETRIES = 5
SERVER_WAIT_SECONDS = 60.0


class RateLimited(KeepsRuns, RuntimeError):
    """대화형 시간 예산 안에 요청 자리가 나지 않는다. 입력·서버 오류 내용을 담지 않는다."""


class WaitDeadline(RateLimited):
    """보내기 전 기다리는 동안 호출 마감에 닿았다. 서버가 거부한 것이 아니다."""


class TestStopped(RuntimeError):
    """연결 시험 대기 중 중지됨."""


# 429 한 번마다 남기는 숫자 칸의 최대 개수(재전송 상한 + 여유). 헤더 원문은 남기지 않는다.
MAX_429_EVENTS = 8


@dataclass
class RateStats:
    waited_seconds: float = 0.0
    http_429_count: int = 0
    # 받은 429마다 {retry_after_s, retry_after_ms, keys_available, waited_s, next_status}. 숫자로 읽히는 값만.
    events_429: list[dict[str, Any]] = field(default_factory=list)


class _StopCheck:
    """요청 자리와 재전송 대기에 같은 멈춤 유예 규칙을 적용한다."""

    def __init__(self, clock: Callable[[], float], cancelled: Callable[[], bool] | None = None) -> None:
        self.clock, self.cancelled = clock, cancelled
        self.since: float | None = None

    def __call__(self) -> bool:
        if self.cancelled is not None and self.cancelled():
            raise TestStopped("연결 시험 중지")
        abandoned = abandoned_call()
        if abandoned is not None and abandoned.is_set():
            raise JobInterrupted()
        stop = job_stop_requested()
        if stop is not None and stop():
            self.since = self.clock() if self.since is None else self.since
            if self.clock() - self.since >= STOP_GRACE_SECONDS:
                raise JobInterrupted()
            return True
        self.since = None
        return False


@dataclass
class _Window:
    sent: deque[float] = field(default_factory=deque)
    blocked_until: float = 0.0


def _with_cause(exc: BaseException) -> tuple[BaseException, ...]:
    return (exc, exc.__cause__) if exc.__cause__ is not None else (exc,)


def http_status(exc: BaseException) -> int | None:
    """연결 클라이언트 오류의 HTTP 상태 코드.

    OpenAI·Anthropic·httpx는 `status_code`에, Google GenAI는 `code`에 담는다. LangChain Google 클라이언트는
    원래 오류를 원인(`__cause__`)으로 감싸므로 원인도 본다.
    """
    for item in _with_cause(exc):
        for name in ("status_code", "code"):
            code = getattr(item, name, None)
            if isinstance(code, int) and not isinstance(code, bool) and 100 <= code < 600:
                return code
    return None


def _headers(exc: BaseException) -> Any:
    for item in _with_cause(exc):
        response = getattr(item, "response", None)
        headers = getattr(response, "headers", None) or getattr(item, "headers", None) or {}
        if headers:
            return headers
    return {}


def _header(headers: Any, name: str) -> Any:
    try:
        return next((v for k, v in headers.items() if str(k).lower() == name), None)
    except (AttributeError, TypeError):
        return None


def _number(raw: Any) -> float | None:
    """헤더 값이 유한한 0 이상 숫자면 그 값, 아니면 버린다(글자는 남기지 않는다)."""
    if raw is None:
        return None
    try:
        value = float(str(raw).strip())
    except ValueError:
        return None
    return value if math.isfinite(value) and value >= 0 else None


def rate_limit_fields(exc: BaseException) -> dict[str, Any]:
    """429 응답에서 정해진 숫자 칸만 읽는다(Retry-After 초·밀리초, 프록시의 남은 키 수)."""
    headers = _headers(exc)
    keys = _number(_header(headers, "x-proxy-keys-available"))
    return {
        "retry_after_s": _number(_header(headers, "retry-after")),
        "retry_after_ms": _number(_header(headers, "retry-after-ms")),
        "keys_available": int(keys) if keys is not None and keys.is_integer() else None,
    }


def retry_after(exc: Exception, wall_time: float) -> float | None:
    headers = _headers(exc)
    raw = _header(headers, "retry-after")
    if raw is None:
        return None
    try:
        seconds = float(raw)
    except (ValueError, TypeError):
        try:
            stamp = parsedate_to_datetime(str(raw))
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=UTC)
            seconds = stamp.timestamp() - wall_time
        except (ValueError, TypeError, OverflowError):
            return None
    return max(0.0, seconds) if math.isfinite(seconds) else None


class RateLimiter:
    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        wall_clock: Callable[[], float] = time.time,
        window: float = WINDOW_SECONDS,
    ) -> None:
        self.clock, self.sleep, self.wall_clock, self.window = clock, sleep, wall_clock, window
        self._guard = RLock()
        self._windows: dict[tuple[str, str], _Window] = {}
        # 서버 429 때문에 기다린 구간(겹치지 않게 합친 [시작, 끝]). 질문 실행 시간에서 뺀다.
        self._server_spans: list[tuple[float, float]] = []
        # 끝난 평가 스레드의 기록은 스레드 객체와 함께 해제한다.
        self._thread_server_spans: WeakKeyDictionary[Thread, list[tuple[float, float]]] = WeakKeyDictionary()

    def wait(self, seconds: float, *, cancelled: Callable[[], bool] | None = None) -> None:
        """일시 실패 대기. 실제·가짜 시계 모두 같은 방식으로 재고 중단을 확인한다."""
        end = self.clock() + seconds
        stopped = _StopCheck(self.clock, cancelled)
        while True:
            stopping = stopped()
            remaining = end - self.clock()
            if remaining <= 0 and not stopping:
                return
            self.sleep(min(POLL_SECONDS, remaining) if remaining > 0 else POLL_SECONDS)

    def _window_delay(self, state: _Window, rpm: int | None, now: float) -> float:
        while state.sent and state.sent[0] <= now - self.window:
            state.sent.popleft()
        # 한도를 낮춘 직후에는 한 자리만 만료되어도 충분하지 않을 수 있다.
        slot = state.sent[-rpm] + self.window if rpm and len(state.sent) >= rpm else now
        return max(0.0, slot - now)

    def _delay(self, state: _Window, rpm: int | None, now: float) -> float:
        return max(self._window_delay(state, rpm, now), state.blocked_until - now)

    def server_delay(self, *, thread: Thread | None = None) -> float:
        """서버 429 대기 누적 초. 스레드를 지정하면 그 스레드의 대기만 합산한다."""
        with self._guard:
            now = self.clock()
            spans = self._server_spans if thread is None else self._thread_server_spans.get(thread, [])
            return sum(max(0.0, min(end, now) - start) for start, end in spans if start < now)

    def _add_server_span(self, start: float, end: float, owner: Thread) -> None:
        """서버 대기 구간을 공용·스레드별 누적에 더한다. 호출자가 _guard를 잡고 있어야 한다."""
        self._server_spans = self._merge_server_span(self._server_spans, start, end)
        self._thread_server_spans[owner] = self._merge_server_span(
            self._thread_server_spans.get(owner, []), start, end
        )

    @staticmethod
    def _merge_server_span(
        spans: list[tuple[float, float]], start: float, end: float
    ) -> list[tuple[float, float]]:
        merged: list[tuple[float, float]] = []
        for s, e in sorted([*spans, (start, end)]):
            if merged and s <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], e))
            else:
                merged.append((s, e))
        return merged

    def _block(
        self,
        key: tuple[str, str],
        exc: Exception,
        *,
        sent_at: float | None = None,
        server_wait_thread: Thread | None = None,
    ) -> None:
        delay = retry_after(exc, self.wall_clock())
        with self._guard:
            state = self._windows.setdefault(key, _Window())
            now = self.clock()
            if delay is None:
                if sent_at is not None:
                    delay = SERVER_WAIT_SECONDS
                else:
                    # 429인데 창에 여유가 있어도 같은 요청을 즉시 반복하지 않는다.
                    delay = max(0.0, state.sent[0] + self.window - now) if state.sent else self.window
            state.blocked_until = max(state.blocked_until, now + delay)
            if sent_at is not None:
                self._add_server_span(sent_at, now + delay, server_wait_thread or current_thread())

    def call[T](
        self,
        key: tuple[str, str],
        rpm: int | None,
        send: Callable[[float | None], T],
        *,
        deadline: float | None = None,
        stats: RateStats | None = None,
        notify: Callable[[float | None], None] | None = None,
        cancelled: Callable[[], bool] | None = None,
        server_wait: bool = False,
        server_wait_thread: Thread | None = None,
    ) -> T:
        """server_wait이면 서버 429를 기다려 다시 보내고(최대 SERVER_WAIT_RETRIES번),
        그동안 늘어난 서버 대기만큼 deadline을 뒤로 미룬다."""
        stats = stats if stats is not None else RateStats()
        base_server = (
            self.server_delay(thread=server_wait_thread) if server_wait and deadline is not None else 0.0
        )

        def limit() -> float | None:
            if deadline is None or not server_wait:
                return deadline
            return deadline + (self.server_delay(thread=server_wait_thread) - base_server)

        retries = 0
        stopped = _StopCheck(self.clock, cancelled)
        # 앞 전송이 받은 429 기록과 받은 시각. 다음 전송의 대기·결과를 채운다.
        pending: tuple[dict[str, Any], float] | None = None

        def report(seconds: float | None) -> None:
            report_rate_wait(seconds)
            if notify is not None:
                notify(seconds)

        try:
            while True:
                while True:
                    stopping = stopped()
                    with self._guard:
                        now = self.clock()
                        state = self._windows.setdefault(key, _Window())
                        delay = self._delay(state, rpm, now)
                        end = limit()
                        # 서버 대기는 마감을 미루므로 우리 창의 대기만 마감과 비교한다.
                        own = self._window_delay(state, rpm, now) if server_wait else delay
                        if end is not None and (now >= end or now + own >= end):
                            raise WaitDeadline("요청 한도")
                        if delay <= 0 and not stopping:
                            state.sent.append(now)
                            break
                        blocked_until = state.blocked_until
                    report(delay)
                    started = self.clock()
                    self.sleep(min(POLL_SECONDS, delay) if delay > 0 else POLL_SECONDS)
                    ended = self.clock()
                    stats.waited_seconds += max(0.0, ended - started)
                    if server_wait and blocked_until > started:
                        # 어느 호출이 받은 429든 연결이 막힌 동안 함께 기다린 시간은 서버 대기다.
                        # 우리 RPM 창 대기는 넣지 않으므로 막힌 시각과 겹친 만큼만 센다.
                        with self._guard:
                            self._add_server_span(
                                started, min(ended, blocked_until), server_wait_thread or current_thread()
                            )
                report(None)
                # 다른 스레드가 기다리는 동안 중지됐으면 전송하지 않는다.
                if stopped():
                    continue
                end = limit()
                remaining = max(0.0, end - self.clock()) if end is not None else None
                sent_at = self.clock()
                if pending is not None:
                    pending[0]["waited_s"] = round(max(0.0, sent_at - pending[1]), 3)
                try:
                    result = send(remaining)
                except Exception as exc:
                    status = http_status(exc)
                    if pending is not None:
                        pending[0]["next_status"] = status if status is not None else "error"
                        pending = None
                    if status != 429:
                        raise
                    stats.http_429_count += 1
                    event: dict[str, Any] = {**rate_limit_fields(exc), "waited_s": None, "next_status": None}
                    if len(stats.events_429) < MAX_429_EVENTS:
                        stats.events_429.append(event)
                    pending = (event, self.clock())
                    waiting = server_wait and deadline is not None
                    self._block(
                        key, exc, sent_at=sent_at if waiting else None, server_wait_thread=server_wait_thread
                    )
                    if deadline is not None and retries >= (SERVER_WAIT_RETRIES if waiting else 1):
                        raise RateLimited("요청 한도") from None
                    retries += 1
                else:
                    if pending is not None:
                        pending[0]["next_status"] = "ok"
                    return result
        finally:
            if pending is not None and pending[0]["next_status"] is None:
                # 다시 보내지 못하고 끝났다(재전송 상한·마감·중지).
                pending[0]["next_status"] = "gave_up"
            report(None)
            if stats.waited_seconds > 0 or stats.http_429_count:
                logging.getLogger(__name__).info(
                    "",
                    extra={
                        "safe_event": "llm_rate_wait",
                        "waited_seconds": round(stats.waited_seconds, 3),
                        "http_429_count": stats.http_429_count,
                    },
                )


# 게이트웨이는 요청마다 새로 만들어도 연결 이름별 이력은 이 객체에서 합친다.
PROCESS_RATE_LIMITER = RateLimiter()
