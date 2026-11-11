"""한 작업 실행 프로세스 안에서 Ollama와 임베딩의 GPU 사용 순서를 지킨다."""

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from threading import RLock, Timer
from time import monotonic, sleep
from typing import Literal

from mailmgr.core.store import now_utc

GpuUser = Literal["ollama", "embedding", "reranker"]


@dataclass(frozen=True)
class GpuMemory:
    required_gb: float
    available_gb: float


class GpuInterrupted(BaseException):
    """항목 실패가 아닌 실행 중단. 기능별 Exception 격리를 지나 묶음 전체를 되돌린다."""

    def __init__(self, reason: str | None = None) -> None:
        self.reason = reason


MemoryChecker = Callable[[GpuUser, str | None], GpuMemory | None]


class GpuLease:
    def __init__(
        self,
        unloaders: Mapping[GpuUser, Callable[[], None]],
        *,
        clock: Callable[[], float] = monotonic,
        idle_seconds: float = 600,
        checker: MemoryChecker | None = None,
        wait: Callable[[float], None] = sleep,
        poll_seconds: float = 0.25,
    ) -> None:
        self._unloaders = dict(unloaders)
        self.lock = RLock()
        self.owner: GpuUser | None = None
        self._foreground = False
        self._clock, self._idle_seconds = clock, idle_seconds
        self._last_search = clock()
        self._timer: Timer | None = None
        self.checker, self._wait, self._poll_seconds = checker, wait, poll_seconds
        self._timeout = 1800.0
        self._stop_requested: Callable[[], bool] = lambda: False
        self._model: object = None
        self.waiting: dict[str, float | str] | None = None

    def configure_wait(self, *, timeout: float, stop_requested: Callable[[], bool]) -> None:
        self._timeout, self._stop_requested = timeout, stop_requested

    def forget_model(self, user: GpuUser) -> None:
        """기능이 같은 사용자 안에서 모델을 직접 내린 경우 다음 적재 전에 다시 확인한다."""
        with self.lock:
            if self.owner == user:
                self._model = object()

    def acquire(self, user: GpuUser, model: str | None = None) -> None:
        with self.lock:
            self._acquire(user, model)
            self._foreground = False

    def release_background(self, user: GpuUser) -> None:
        with self.lock:
            if not self._foreground:
                self.release(user)

    @contextmanager
    def query_use(self, model: str) -> Iterator[bool]:
        """적재가 양보한 뒤에만 질의 모델을 사용한다. 추론 동안 소유권을 보호한다."""
        acquired = self.lock.acquire(blocking=False)
        if not acquired:
            yield False
            return
        try:
            if self.owner is not None and not self._foreground:
                yield False
                return
            available = self._acquire("ollama", model, wait=False)
            if available:
                self._foreground = True
            yield available
        finally:
            self.lock.release()

    def _acquire(self, user: GpuUser, model: str | None = None, *, wait: bool = True) -> bool:
        if user not in self._unloaders:
            raise ValueError(f"알 수 없는 GPU 사용자: {user}")
        if self.owner == user and self._model == model:
            return True
        started = self._clock()
        check_at = started
        try:
            while self.checker is not None:
                if wait and self._stop_requested():
                    raise GpuInterrupted()
                memory = self.checker(user, model)
                if memory is None or memory.required_gb + 1 <= memory.available_gb:
                    break
                if not wait:
                    return False
                self.waiting = {
                    "required_gb": memory.required_gb + 1,
                    "available_gb": memory.available_gb,
                    "started_at": self.waiting["started_at"] if self.waiting else now_utc(),
                }
                if self._clock() - started >= self._timeout:
                    raise GpuInterrupted("gpu_busy")
                # 측정은 1분 간격, 중단 확인은 짧은 간격이다. 모델 적재 잠금은 유지하므로
                # 검색은 search_use의 비대기 경로로 즉시 빠진다.
                check_at = min(check_at + 60, started + self._timeout)
                while self._clock() < check_at:
                    if self._stop_requested():
                        raise GpuInterrupted()
                    self._wait(min(self._poll_seconds, check_at - self._clock()))
        finally:
            self.waiting = None
        if self.owner is not None and (self.owner != user or self._model != model):
            # 내리기가 실패하면 소유권을 넘기지 않는다.
            self._unloaders[self.owner]()
        self.owner = user
        self._model = model
        return True

    def release(self, user: GpuUser) -> None:
        with self.lock:
            if self.owner == user:
                self._unloaders[user]()
                self.owner = None
                self._model = None
                if self._timer is not None:
                    self._timer.cancel()
                    self._timer = None

    def expire_idle(self) -> None:
        with self.lock:
            if self.owner == "reranker" and self._clock() - self._last_search >= self._idle_seconds:
                self.release("reranker")

    @contextmanager
    def search_use(self) -> Iterator[bool]:
        """검색은 빌드 임대나 진행 중인 GPU 작업을 기다리지 않는다."""
        acquired = self.lock.acquire(blocking=False)
        if not acquired:
            yield False
            return
        try:
            self.expire_idle()
            if self.owner in {"ollama", "embedding"} and not self._foreground:
                yield False
                return
            if not self._acquire("reranker", wait=False):
                yield False
                return
            self._foreground = True
            self._last_search = self._clock()
            if self._timer is not None:
                self._timer.cancel()
            self._timer = Timer(self._idle_seconds, self.expire_idle)
            self._timer.daemon = True
            self._timer.start()
            yield True
        finally:
            self.lock.release()
