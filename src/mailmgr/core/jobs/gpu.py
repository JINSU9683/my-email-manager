"""한 작업 실행 프로세스 안에서 Ollama와 임베딩의 GPU 사용 순서를 지킨다."""

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from threading import RLock, Timer
from time import monotonic
from typing import Literal

GpuUser = Literal["ollama", "embedding", "reranker"]


class GpuLease:
    def __init__(
        self,
        unloaders: Mapping[GpuUser, Callable[[], None]],
        *,
        clock: Callable[[], float] = monotonic,
        idle_seconds: float = 600,
    ) -> None:
        self._unloaders = dict(unloaders)
        self.lock = RLock()
        self.owner: GpuUser | None = None
        self._clock, self._idle_seconds = clock, idle_seconds
        self._last_search = clock()
        self._timer: Timer | None = None

    def acquire(self, user: GpuUser) -> None:
        with self.lock:
            self._acquire(user)

    def _acquire(self, user: GpuUser) -> None:
        if user not in self._unloaders:
            raise ValueError(f"알 수 없는 GPU 사용자: {user}")
        if self.owner is not None and self.owner != user:
            # 내리기가 실패하면 소유권을 넘기지 않는다.
            self._unloaders[self.owner]()
        self.owner = user

    def release(self, user: GpuUser) -> None:
        with self.lock:
            if self.owner == user:
                self._unloaders[user]()
                self.owner = None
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
            if self.owner in {"ollama", "embedding"}:
                yield False
                return
            self._acquire("reranker")
            self._last_search = self._clock()
            if self._timer is not None:
                self._timer.cancel()
            self._timer = Timer(self._idle_seconds, self.expire_idle)
            self._timer.daemon = True
            self._timer.start()
            yield True
        finally:
            self.lock.release()
