"""이벤트 루프가 멈춘 동안 서버가 무엇을 하고 있었는지 남긴다(`loop_stall`).

루프가 멈추면 모든 화면 요청이 함께 기다린다. 느린 요청 기록만으로는 루프를 막은 쪽과 그 뒤에서 기다린 쪽을
구별할 수 없어, 별도 스레드가 멈춘 순간의 실행 위치(모듈·함수·줄)를 본다. 값·경로·메시지는 남기지 않는다.
"""

from __future__ import annotations

import asyncio
import logging
import sys
import threading
import time
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from types import FrameType

logger = logging.getLogger(__name__)

INTERVAL_S = 0.1  # 루프 박동과 감시 주기
SAMPLE_S = 0.2  # 이만큼 늦으면 실행 위치를 모으기 시작한다
STALL_S = 0.5  # 이만큼 멈췄으면 기록한다(진단 스크립트의 멈춤 기준과 같다)
ONGOING_S = 5.0  # 끝나지 않는 멈춤도 흔적이 남게 한 번 먼저 기록한다
MAX_THREADS = 5

# 가장 안쪽이 이 모듈이면 일하지 않고 기다리는 스레드다.
_WAITING = frozenset(
    {
        "concurrent.futures.thread",
        "multiprocessing.connection",
        "queue",
        "selectors",
        "socket",
        "ssl",
        "subprocess",
        "threading",
    }
)


def _place(frame: FrameType) -> str:
    return f"{_module(frame)}:{frame.f_code.co_name}:{frame.f_lineno}"


def _module(frame: FrameType) -> str:
    return str(frame.f_globals.get("__name__", "?"))


def _own(frame: FrameType) -> FrameType | None:
    """가장 안쪽의 mailmgr 코드. 감시 코드 자신은 뺀다."""
    current: FrameType | None = frame
    while current is not None:
        name = _module(current)
        if name.startswith("mailmgr.") and name != __name__:
            return current
        current = current.f_back
    return None


def _position(frame: FrameType) -> str:
    """mailmgr 코드의 위치와, 그 안에서 부른 다른 모듈의 위치(`안쪽 < mailmgr`)."""
    own = _own(frame)
    if own is None or own is frame:
        return _place(frame)
    return f"{_place(frame)} < {_place(own)}"


class LoopWatch:
    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop
        self._loop_thread = threading.get_ident()
        self._beat = time.perf_counter()
        self._ended: list[float] = []
        self._handle: asyncio.TimerHandle | None = None
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._watch, name="mailmgr-loop-watch", daemon=True)
        self._reset()

    def start(self) -> None:
        self._handle = self._loop.call_later(INTERVAL_S, self._tick)
        self._thread.start()

    def close(self) -> None:
        if self._handle is not None:
            self._handle.cancel()
        self._stop.set()
        self._thread.join()

    def _tick(self) -> None:
        now = time.perf_counter()
        late = now - self._beat - INTERVAL_S
        # 박동을 먼저 고치면 감시 스레드가 끝난 멈춤을 놓치고 모은 위치를 버릴 수 있다.
        if late >= STALL_S:
            self._ended.append(late)
        self._beat = now
        self._handle = self._loop.call_later(INTERVAL_S, self._tick)

    def _reset(self) -> None:
        self._places: Counter[str] = Counter()
        self._threads: Counter[str] = Counter()
        self._frozen = 0.0
        self._warned = False

    def _watch(self) -> None:
        woke = time.perf_counter()
        while not self._stop.wait(INTERVAL_S):
            now = time.perf_counter()
            # 감시 스레드도 못 돌았다: 다른 스레드가 GIL을 놓지 않았거나 PC 전체가 멈췄다.
            frozen = now - woke - INTERVAL_S
            woke = now
            late = now - self._beat - INTERVAL_S
            if late >= SAMPLE_S or self._ended:
                if frozen >= SAMPLE_S:
                    self._frozen += frozen
                self._sample(loop=late >= SAMPLE_S)
            if self._ended:
                self._report(self._ended.pop(0))
                self._reset()
            elif late >= ONGOING_S and not self._warned:
                self._report(late, ongoing=True)
                self._warned = True
            elif late < SAMPLE_S:
                self._reset()

    def _sample(self, *, loop: bool) -> None:
        for ident, frame in sys._current_frames().items():
            if ident == self._loop_thread:
                if loop:
                    self._places[_position(frame)] += 1
            elif (
                ident != threading.get_ident()
                and _module(frame) not in _WAITING
                and (own := _own(frame)) is not None
            ):
                self._threads[_place(own)] += 1

    def _report(self, seconds: float, *, ongoing: bool = False) -> None:
        detail = "ongoing" if ongoing else "frozen" if self._frozen >= seconds / 2 else "loop"
        logger.warning(
            "",
            extra={
                "safe_event": "loop_stall",
                "seconds": round(seconds, 3),
                # 멈춘 동안 루프가 가장 오래 있던 자리. 못 봤으면(통째로 멈춤) 빈 값이다.
                "category": self._places.most_common(1)[0][0] if self._places else "",
                "detail": detail,
                "threads": [place for place, _ in self._threads.most_common(MAX_THREADS)],
            },
        )


@contextmanager
def watch_loop() -> Iterator[None]:
    """지금 도는 이벤트 루프를 감시한다. 루프 안에서 연다."""
    watch = LoopWatch(asyncio.get_running_loop())
    watch.start()
    try:
        yield
    finally:
        watch.close()
