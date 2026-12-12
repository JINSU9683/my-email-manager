"""가져오기 집계용 메모리 캐시, DB 변경 감지(`PRAGMA data_version`), 동시 계산 합치기(single-flight).

- `SummaryCache`: 무효가 되면 요청이 새 계산을 기다린다.
- `StaleCache`: 무효가 돼도 직전 값을 바로 주고 새 계산은 뒤 스레드에서 한 번만 한다.
"""

from __future__ import annotations

import copy
import logging
import sqlite3
import threading
from collections.abc import Callable
from pathlib import Path
from time import monotonic
from typing import Any, TypeVar, cast

T = TypeVar("T")

DEFAULT_SUMMARY_CACHE_TTL = 30.0
# 종료할 때 뒤 계산이 멈추기를 기다리는 한도. 계산은 `closing`을 보고 곧 멈춘다.
CLOSE_WAIT_S = 10.0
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


class _Refresh(_Flight):
    def __init__(self, version: object) -> None:
        super().__init__()
        self.version = version


class StaleCache:
    """직전 값을 먼저 주는 캐시(stale-while-revalidate). 값은 마지막 범위(`scope`) 하나만 기억한다.

    - `version`만 바뀌면(DB 커밋) 직전 값을 바로 주고, 새 계산은 뒤 스레드에서 범위마다 하나만 돈다.
      도는 동안 버전이 더 바뀌어도 새로 시작하지 않고, 끝난 뒤의 요청이 다음 계산을 시작한다.
    - `scope`가 바뀌면(저장소 교체·설정 변경) 직전 값은 뜻이 다르므로 버리고 새 계산을 기다린다.
      늦게 끝난 옛 범위의 계산은 저장하지 않는다.
    - 실패는 기억하지 않는다. 기다리던 요청에는 예외를 주고, 직전 값이 있으면 그대로 두며, 다음 요청이
      다시 계산한다.

    계산은 `closing`이 켜지면 멈춰야 한다. `close()`는 도는 계산이 끝나기를 기다린다.
    """

    def __init__(self) -> None:
        self.closing = threading.Event()
        self._lock = threading.Lock()
        self._scope: object = _UNSET
        self._entry: tuple[object, Any] | None = None  # (version, value)
        self._flights: dict[object, tuple[_Refresh, threading.Thread]] = {}

    @property
    def refreshing(self) -> bool:
        with self._lock:
            return bool(self._flights)

    def get(self, scope: object, version: object, compute: Callable[[], T]) -> tuple[T, bool]:
        """값과, 그 값이 `version`보다 앞선 것인지(뒤에서 다시 계산하는 중인지)."""
        with self._lock:
            self._enter(scope)
            if self._entry is not None:
                stale = self._entry[0] != version
                if stale and not self.closing.is_set():
                    self._start(scope, version, compute)
                return cast(T, copy.deepcopy(self._entry[1])), stale
            flight = self._start(scope, version, compute)
        flight.done.wait()
        if flight.error is not None:
            raise flight.error
        stale = flight.version != version
        if stale:
            # 먼저 돌던 계산(서버 시작 때 미리 세기 등)에 합류했고 그사이 커밋이 있었다.
            with self._lock:
                if self._scope == scope and not self.closing.is_set():
                    self._start(scope, version, compute)
        return cast(T, copy.deepcopy(flight.value)), stale

    def prepare(self, scope: object, version: object, compute: Callable[[], object]) -> None:
        """기다리지 않고 미리 계산해 둔다."""
        with self._lock:
            self._enter(scope)
            if self._entry is None or self._entry[0] != version:
                self._start(scope, version, compute)

    def open(self) -> None:
        """닫은 캐시를 빈 상태로 다시 쓴다."""
        with self._lock:
            self._scope, self._entry = _UNSET, None
            self.closing.clear()

    def close(self) -> None:
        """도는 계산을 멈추게 하고 끝나기를 기다린다. 그 뒤로는 새 계산을 시작하지 않는다."""
        self.closing.set()
        with self._lock:
            threads = [thread for _, thread in self._flights.values()]
        for thread in threads:
            thread.join(timeout=CLOSE_WAIT_S)

    def _enter(self, scope: object) -> None:
        if self._scope != scope:
            self._scope, self._entry = scope, None

    def _start(self, scope: object, version: object, compute: Callable[[], object]) -> _Refresh:
        running = self._flights.get(scope)
        if running is not None:
            return running[0]
        if self.closing.is_set():
            raise RuntimeError("닫은 캐시입니다")
        flight = _Refresh(version)
        thread = threading.Thread(
            target=self._run, args=(flight, scope, compute), name="mailmgr-stale-cache", daemon=True
        )
        thread.start()  # 시작하지 못하면 예외를 내고 흔적을 남기지 않는다
        self._flights[scope] = flight, thread
        return flight

    def _run(self, flight: _Refresh, scope: object, compute: Callable[[], object]) -> None:
        try:
            flight.value = compute()
        except BaseException as exc:
            flight.error = exc
            if not self.closing.is_set():
                # 직전 값을 계속 보이므로 화면에는 드러나지 않는다. 기록만 남긴다.
                logging.getLogger(__name__).warning(
                    "", exc_info=True, extra={"safe_event": "stale_cache_refresh_failed"}
                )
        with self._lock:
            if flight.error is None and self._scope == scope and not self.closing.is_set():
                self._entry = flight.version, flight.value
            del self._flights[scope]
            flight.done.set()
