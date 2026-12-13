"""답변 평가의 동시 실행 칸 수 자동 조정(하나씩 늘리고 하나씩 줄이는 AIMD 변형).

모델 호출 시도 결과(`core.llm.gateway.CallSignal`)를 받아 칸 수를 정하고,
작업 스레드는 새 문항을 가져가기 전에 `acquire`로 자리를 기다린다. 이미 돌고 있는 문항은 끊지 않는다.
판단 근거는 docs/design-docs/agent-qa-design.md의 "칸 수 자동 조정".
"""

from __future__ import annotations

import re
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from statistics import median
from threading import Condition
from time import monotonic

from mailmgr.core.llm.gateway import CallSignal

MAX_LANES = 16
DEFAULT_START = 4
# 늘림: 마지막 변경 뒤 보낸 호출 중 성공 이만큼이 실패 없이 모이면 판단한다.
INCREASE_AFTER = 60
# 늘림: 그 묶음의 지연 중앙값이 지금까지 가장 좋았던 묶음의 이 배 이하일 때만.
SLOW_RATIO = 1.5
# 줄인 뒤 이 초 동안은 늘리지 않는다.
HOLD_AFTER_DECREASE = 300.0
# 지연 = 걸린 초 ÷ max(출력 토큰, 이 값). 짧은 도구 호출 응답이 고정 지연에 끌려가지 않게 한다.
LATENCY_FLOOR_TOKENS = 64
FAILURES = frozenset({"rate_limited", "timeout", "server_error"})
# 줄임: 마지막 변경 뒤 보낸 최근 호출 이만큼 중 다시 보내 성공한 429가 RETRIED_LIMIT개 이상이면.
RETRIED_WINDOW = 60
RETRIED_LIMIT = 15

_AUTO = re.compile(r"auto(?:\((\d+)-(\d+)\))?")


def parse_auto(count: str) -> tuple[int, int] | None:
    """`auto` 또는 `auto(a-b)`면 (최소, 최대) 칸, 아니면 None. 범위가 1~16 밖이거나 a>b면 ValueError."""
    match = _AUTO.fullmatch(count.strip())
    if match is None:
        return None
    low, high = (int(match[1]), int(match[2])) if match[1] else (1, MAX_LANES)
    if not 1 <= low <= high <= MAX_LANES:
        raise ValueError(f"자동 칸 범위는 1~{MAX_LANES} 안에서 최소≤최대여야 합니다")
    return low, high


def latency(signal: CallSignal) -> float:
    return signal.seconds / max(signal.output_tokens or 0, LATENCY_FLOOR_TOKENS)


@dataclass
class Segment:
    lanes: int
    started: datetime
    ended: datetime | None = None
    questions: int = 0


@dataclass
class _State:
    limit: int
    changed_at: float
    decreased_at: float | None = None
    window: list[float] = field(default_factory=list)
    # 마지막 변경 뒤 보낸 호출의 "다시 보내 성공한 429" 여부(최근 RETRIED_WINDOW개).
    recent: deque[bool] = field(default_factory=lambda: deque(maxlen=RETRIED_WINDOW))
    best: float | None = None
    active: int = 0


class AdaptiveLanes:
    """한 연결의 동시 실행 칸 수. 회차(`--repeat`)가 바뀌어도 같은 객체를 써서 상태를 잇는다."""

    def __init__(
        self,
        endpoint: str,
        low: int = 1,
        high: int = MAX_LANES,
        *,
        start: int = DEFAULT_START,
        clock: Callable[[], float] = monotonic,
        wall: Callable[[], datetime] = lambda: datetime.now().astimezone(),
        log: Callable[[str], None] = lambda _line: None,
    ) -> None:
        self.endpoint, self.low, self.high = endpoint, low, high
        self.clock, self.wall, self.log = clock, wall, log
        self._state = _State(min(high, max(low, start)), clock())
        self._cond = Condition()
        self.segments: list[Segment] = [Segment(self._state.limit, wall())]

    @property
    def limit(self) -> int:
        with self._cond:
            return self._state.limit

    @property
    def active(self) -> int:
        with self._cond:
            return self._state.active

    def observe(self, signal: CallSignal) -> None:
        """모델 호출 시도 하나의 결과. 마지막 변경 전에 보낸 호출은 판단에 쓰지 않는다."""
        if signal.endpoint != self.endpoint or signal.outcome not in FAILURES | {"ok", "retried_429"}:
            return
        with self._cond:
            state = self._state
            if signal.started < state.changed_at:
                return
            if signal.outcome in FAILURES:
                state.window.clear()
                if state.limit > self.low:
                    self._change(state.limit - 1, signal.outcome)
                return
            state.recent.append(signal.outcome == "retried_429")
            if signal.outcome == "retried_429":
                # 게이트웨이가 기다렸다 다시 보내 흡수한 429는 자주 쌓일 때만 줄인다. 성공 수에도 세지 않는다.
                if sum(state.recent) >= RETRIED_LIMIT and state.limit > self.low:
                    self._change(state.limit - 1, f"재시도 429 {sum(state.recent)}/{len(state.recent)}")
                return
            state.window.append(latency(signal))
            if len(state.window) < INCREASE_AFTER:
                return
            middle = median(state.window)
            state.window.clear()
            state.best = middle if state.best is None else min(state.best, middle)
            held = state.decreased_at is not None and self.clock() - state.decreased_at < HOLD_AFTER_DECREASE
            if state.limit < self.high and not held and middle <= SLOW_RATIO * state.best:
                self._change(state.limit + 1, f"성공 {INCREASE_AFTER}회 지연 {middle:.3f}초/토큰")

    def _change(self, new: int, reason: str) -> None:
        state, old = self._state, self._state.limit
        now = self.clock()
        state.limit, state.changed_at = new, now
        state.window.clear()
        state.recent.clear()
        if new < old:
            state.decreased_at = now
        at = self.wall()
        self.segments[-1].ended = at
        self.segments.append(Segment(new, at))
        self.log(f"{at.isoformat(timespec='seconds')} {self.endpoint} {old}→{new} {reason}")
        self._cond.notify_all()

    def acquire(self, stopping: Callable[[], bool]) -> bool:
        """돌고 있는 문항 수가 칸 수보다 적어질 때까지 기다려 자리를 잡는다. 중지면 False."""
        with self._cond:
            while self._state.active >= self._state.limit:
                if stopping():
                    return False
                self._cond.wait(0.2)
            if stopping():
                return False
            self._state.active += 1
            return True

    def started(self) -> None:
        """잡은 자리로 새 문항을 시작했다(칸 구간의 문항 수)."""
        with self._cond:
            self.segments[-1].questions += 1

    def release(self) -> None:
        with self._cond:
            self._state.active -= 1
            self._cond.notify_all()

    def close(self) -> None:
        with self._cond:
            if self.segments[-1].ended is None:
                self.segments[-1].ended = self.wall()

    def summary(self) -> str:
        """칸 구간 한 줄: 칸 수, 시작~끝 시각, 그 칸에서 시작한 문항 수."""
        with self._cond:
            parts = [
                f"{s.lanes}칸 {s.started:%H:%M:%S}~{(s.ended or self.wall()):%H:%M:%S} 문항 {s.questions}"
                for s in self.segments
            ]
        return f"칸 구간({self.endpoint}, 자동 {self.low}~{self.high}): " + " · ".join(parts)
