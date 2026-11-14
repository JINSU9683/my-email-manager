"""검색 요청의 모델 준비 기한. 원격 구현과 검색 기능이 같은 예산을 쓴다."""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from time import monotonic

_deadline: ContextVar[float | None] = ContextVar("embedding_readiness_deadline", default=None)


@contextmanager
def query_readiness_budget(seconds: float = 2) -> Iterator[None]:
    """앞선 질의 분석·프로세스 시작 대기도 포함하며 요청 종료 때 문맥을 복원한다."""
    parent = _deadline.get()
    deadline = monotonic() + seconds
    token = _deadline.set(min(parent, deadline) if parent is not None else deadline)
    try:
        yield
    finally:
        _deadline.reset(token)


def query_readiness_remaining(seconds: float | None = None) -> float:
    """문맥 밖의 직접 호출은 기본 예산을 쓰고, 준비된 모델은 0초에도 바로 쓸 수 있다."""
    deadline = _deadline.get()
    if deadline is None:
        return 2.0 if seconds is None else seconds
    remaining = max(0.0, deadline - monotonic())
    return remaining if seconds is None else min(seconds, remaining)


def query_readiness_active() -> bool:
    """검색 문맥에서만 준비 전 토큰 계산을 생략하고, 적재의 토큰 계산은 계속 기다린다."""
    return _deadline.get() is not None
