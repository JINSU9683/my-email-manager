"""가져오기 집계용 짧은 메모리 캐시와 동시 계산 합치기(single-flight)."""

from __future__ import annotations

import copy
import threading
from collections.abc import Callable
from time import monotonic
from typing import Any, TypeVar, cast

T = TypeVar("T")

DEFAULT_SUMMARY_CACHE_TTL = 30.0
_UNSET = object()


class _Flight:
    def __init__(self) -> None:
        self.done = threading.Event()
        self.value: Any = None
        self.error: BaseException | None = None


class SummaryCache:
    """TTL 동안 집계 결과를 기억하고, 같은 (스탬프, 키)의 동시 계산을 한 번만 실행한다.

    `stamp`가 바뀌면(예: 진행 중 빌드의 `(id, state)` 묶음 변경) 기존 캐시를 즉시 비운다.
    `ttl <= 0`이면 캐시하지 않고 매번 계산한다.
    """

    def __init__(
        self,
        ttl: float = DEFAULT_SUMMARY_CACHE_TTL,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        self._ttl = ttl
        self._clock = clock
        self._lock = threading.Lock()
        self._stamp: object = _UNSET
        self._entries: dict[object, tuple[float, Any]] = {}
        self._inflight: dict[tuple[object, object], _Flight] = {}

    def get_or_compute(self, stamp: object, key: object, compute: Callable[[], T]) -> T:
        if self._ttl <= 0:
            return compute()
        flight_key = (stamp, key)
        with self._lock:
            now = self._clock()
            if self._stamp != stamp:
                self._entries.clear()
                self._stamp = stamp
            cached = self._entries.get(key)
            if cached is not None and now - cached[0] < self._ttl:
                return cast(T, copy.deepcopy(cached[1]))
            flight = self._inflight.get(flight_key)
            leader = flight is None
            if flight is None:
                flight = _Flight()
                self._inflight[flight_key] = flight
        if not leader:
            flight.done.wait()
            if flight.error is not None:
                raise flight.error
            return cast(T, copy.deepcopy(flight.value))
        try:
            value = compute()
        except BaseException as exc:
            with self._lock:
                flight.error = exc
                self._inflight.pop(flight_key, None)
                flight.done.set()
            raise
        with self._lock:
            flight.value = value
            if self._stamp == stamp:
                self._entries[key] = (self._clock(), copy.deepcopy(value))
            self._inflight.pop(flight_key, None)
            flight.done.set()
        return copy.deepcopy(value)
