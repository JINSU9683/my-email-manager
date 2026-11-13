"""실행 중 대기 초의 일시적 진행 표시. DB 트랜잭션·메일 내용을 보관하지 않는다."""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from math import ceil
from pathlib import Path
from threading import RLock


@dataclass
class _Wait:
    seconds: int | None = None
    active: bool = True


_current: ContextVar[_Wait | None] = ContextVar("job_wait", default=None)
_guard = RLock()
_waits: dict[tuple[Path, int], _Wait] = {}


@contextmanager
def job_wait(data_dir: Path, job_id: int) -> Iterator[None]:
    key = (data_dir.resolve(), job_id)
    state = _Wait()
    with _guard:
        _waits[key] = state
    token = _current.set(state)
    try:
        yield
    finally:
        _current.reset(token)
        with _guard:
            state.active = False
            _waits.pop(key, None)


def report_rate_wait(seconds: float | None) -> None:
    state = _current.get()
    with _guard:
        if state is not None and state.active:
            state.seconds = ceil(seconds) if seconds is not None else None


def rate_waits(data_dir: Path) -> dict[int, int]:
    directory = data_dir.resolve()
    with _guard:
        return {
            job: state.seconds
            for (path, job), state in _waits.items()
            if path == directory and state.seconds is not None
        }
