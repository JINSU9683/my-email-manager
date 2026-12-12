"""가져오기 집계용 메모리 캐시, DB 변경 감지(`PRAGMA data_version`), 동시 계산 합치기(single-flight)."""

from __future__ import annotations

import copy
import sqlite3
import threading
from collections.abc import Callable
from pathlib import Path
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


class DataVersionProbe:
    """오래 사는 전용 읽기 연결 하나로 SQLite `PRAGMA data_version`을 읽는다.

    다른 연결(적재 스레드·요청 쓰기·외부 `mailmgr run` 프로세스 등)이 커밋할 때마다 값이 늘어나므로,
    쓰기가 없는 동안에는 비싼 집계 캐시를 시간 만료 없이 안전하게 재사용할 수 있다.
    트랜잭션을 열어 두지 않아 WAL 체크포인트를 막지 않는다.
    """

    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path
        self._lock = threading.Lock()
        self._conn: sqlite3.Connection | None = None

    def version(self) -> int:
        with self._lock:
            if self._conn is None:
                uri = f"{self._db_path.resolve().as_uri()}?mode=ro"
                conn = sqlite3.connect(uri, uri=True, isolation_level=None, check_same_thread=False)
                conn.execute("PRAGMA busy_timeout = 5000")
                self._conn = conn
            row = self._conn.execute("PRAGMA data_version").fetchone()
            return int(row[0]) if row is not None else 0

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None


class SummaryCache:
    """집계 결과를 기억하고, 같은 (스탬프, 키)의 동시 계산을 한 번만 실행한다.

    `stamp`가 바뀌면(예: 빌드 상태 변경 또는 `PRAGMA data_version` 증가) 기존 캐시를 즉시 비운다.
    `ttl`이 `None`이면 시간으로 만료하지 않고 스탬프·키 변경으로만 무효화한다.
    `ttl <= 0`이면 캐시하지 않고 매번 계산한다.
    """

    def __init__(
        self,
        ttl: float | None = DEFAULT_SUMMARY_CACHE_TTL,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        self._ttl = ttl
        self._clock = clock
        self._lock = threading.Lock()
        self._stamp: object = _UNSET
        self._entries: dict[object, tuple[float, Any]] = {}
        self._inflight: dict[tuple[object, object], _Flight] = {}

    def get_or_compute(self, stamp: object, key: object, compute: Callable[[], T]) -> T:
        if self._ttl is not None and self._ttl <= 0:
            return compute()
        flight_key = (stamp, key)
        with self._lock:
            now = self._clock()
            if self._stamp != stamp:
                self._entries.clear()
                self._stamp = stamp
            cached = self._entries.get(key)
            if cached is not None and (self._ttl is None or now - cached[0] < self._ttl):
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
