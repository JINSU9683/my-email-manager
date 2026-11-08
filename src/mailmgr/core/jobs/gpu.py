"""한 작업 실행 프로세스 안에서 Ollama와 임베딩의 GPU 사용 순서를 지킨다."""

from collections.abc import Callable, Mapping
from typing import Literal

GpuUser = Literal["ollama", "embedding"]


class GpuLease:
    def __init__(self, unloaders: Mapping[GpuUser, Callable[[], None]]) -> None:
        self._unloaders = dict(unloaders)
        self.owner: GpuUser | None = None

    def acquire(self, user: GpuUser) -> None:
        if user not in self._unloaders:
            raise ValueError(f"알 수 없는 GPU 사용자: {user}")
        if self.owner is not None and self.owner != user:
            # 내리기가 실패하면 소유권을 넘기지 않는다.
            self._unloaders[self.owner]()
        self.owner = user

    def release(self, user: GpuUser) -> None:
        if self.owner == user:
            self._unloaders[user]()
            self.owner = None
