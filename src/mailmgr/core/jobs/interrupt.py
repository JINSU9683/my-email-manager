"""오래 걸리는 항목 끊기: 멈춤 요청 뒤 정한 시간 안에 끝나지 않는 호출은 기다리지 않고 버린다.

LLM·임베딩 호출은 보조 스레드에서 돌리고, 작업 스레드는 짧은 간격으로 멈춤 요청을 확인하며 기다린다.
멈춤 요청 뒤 `grace`초가 지나도 끝나지 않으면 결과를 버리고 `JobInterrupted`를 낸다(그 항목은 쓰지
않으며 실패로 세지 않는다). 버린 호출은 보조 스레드에서 끝까지 돌지만 결과는 아무 데도 쓰이지 않는다.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Hashable, Iterator
from concurrent.futures import Future
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from dataclasses import dataclass
from time import monotonic
from typing import Any, cast

STOP_GRACE_SECONDS = 4.0  # 끊은 뒤 되돌리기·기록 시간까지 더해 실제 멈춤이 5초 안에 들게 한다.
_abandoned: ContextVar[threading.Event | None] = ContextVar("abandoned_model_call", default=None)
_background: ContextVar[bool] = ContextVar("background_job", default=False)
_job_stop: ContextVar[Callable[[], bool] | None] = ContextVar("background_stop", default=None)


def abandoned_call() -> threading.Event | None:
    """입출력 어댑터가 버려진 계산의 대기 요청을 취소할 수 있는 신호(구현 계층을 알지 않는다)."""
    return _abandoned.get()


def is_job_call() -> bool:
    """어댑터가 호출자의 작업 차선을 고를 수 있는 실행 문맥."""
    return _background.get() or _abandoned.get() is not None


@contextmanager
def background_work(stop_requested: Callable[[], bool] | None = None) -> Iterator[None]:
    token = _background.set(True)
    stop_token = _job_stop.set(stop_requested)
    try:
        yield
    finally:
        _background.reset(token)
        _job_stop.reset(stop_token)


def job_stop_requested() -> Callable[[], bool] | None:
    """작업 스레드 안에서 직접 기다리는 어댑터도 같은 멈춤 요청을 확인한다."""
    return _job_stop.get()


class JobInterrupted(BaseException):
    """항목 실패가 아닌 실행 중단. 기능별 Exception 격리를 지나 묶음 전체를 되돌린다."""

    reason: str | None = None


def call_with_stop[T](
    fn: Callable[[], T],
    stop_requested: Callable[[], bool],
    *,
    grace: float = STOP_GRACE_SECONDS,
    poll: float = 0.1,
    clock: Callable[[], float] = monotonic,
) -> T:
    """fn을 보조 스레드에서 실행하고 결과를 돌려준다. fn의 예외는 그대로 다시 낸다.

    멈춤 요청이 `grace`초 동안 이어지면 응답을 기다리지 않고 `JobInterrupted`를 낸다. 요청이 도중에
    철회되면(일시정지하는 중 재개) 기다리기를 계속한다. stop_requested는 호출한 스레드에서만 부른다.
    """
    future: Future[T] = Future()
    abandoned = threading.Event()
    context = copy_context()

    def work() -> None:
        token = _abandoned.set(abandoned)
        # 멈춤 함수는 호출자의 DB 연결을 쓸 수 있다. 보조 스레드는 abandoned 신호만 확인한다.
        stop_token = _job_stop.set(None)
        if not future.set_running_or_notify_cancel():
            return
        try:
            future.set_result(fn())
        except BaseException as exc:  # 호출한 스레드에서 다시 낸다
            future.set_exception(exc)
        finally:
            _job_stop.reset(stop_token)
            _abandoned.reset(token)

    threading.Thread(target=context.run, args=(work,), name="mailmgr-item", daemon=True).start()
    since: float | None = None
    while True:
        try:
            return future.result(timeout=poll)
        except TimeoutError:
            pass
        if stop_requested():
            since = clock() if since is None else since
            if clock() - since >= grace:
                abandoned.set()
                raise JobInterrupted()
        else:
            since = None


class NeedsPreparation(BaseException):
    """쓰기 트랜잭션 안의 코드가 밖에서 할 계산을 만났다. 실행기가 묶음을 되돌리고 work를 한 뒤 다시 돌린다.

    work는 작업 스레드에서 멈춤 확인 함수를 받아 실행한다. 기능별 Exception 격리를 지나도록 BaseException이다.
    """

    def __init__(self, work: Callable[[Callable[[], bool]], None], *, thread: bool = True) -> None:
        super().__init__()
        self.work = work
        # False면 GPU 자리 대기처럼 작업 스레드에서 해야 하는 계산이다(동시 해석도 차례로 한다).
        self.thread = thread


@dataclass(frozen=True)
class _Failed:
    error: Exception


class OutsideWork:
    """오래 걸리는 계산(LLM 호출·GPU 자리 잡기·이미지 변환)을 쓰기 트랜잭션 밖으로 옮긴다.

    트랜잭션 안의 코드는 `get(key, compute)`로 결과를 받는다. 이번 묶음 시도에서 처음 만나는 계산이면
    `NeedsPreparation`으로 묶음을 되돌리고, 실행기가 트랜잭션 밖에서 계산해 저장한 뒤 묶음을 처음부터 다시
    돌린다. 다시 돌 때는 같은 키를 같은 순서로 만나면 저장한 결과(또는 같은 예외)를 돌려주므로, 묶음의
    결과는 트랜잭션 안에서 바로 계산한 것과 같다. 트랜잭션은 DB 읽기·쓰기만 하므로 짧다.

    `thread=True`인 계산은 보조 스레드에서 돌리고 멈춤 요청 뒤 `grace`초가 지나면 버린다(JobInterrupted).
    `thread=False`인 계산(GPU 자리 대기처럼 작업 스레드에서 해야 하는 일)은 작업 스레드에서 바로 한다.
    """

    def __init__(self, grace: float = STOP_GRACE_SECONDS) -> None:
        self.grace = grace
        self.seconds = 0.0  # 트랜잭션 밖에서 쓴 시간(아직 저장되지 않은 묶음 몫)
        self._results: dict[Hashable, list[Any]] = {}
        self._used: dict[Hashable, int] = {}

    @contextmanager
    def attempt(self) -> Iterator[None]:
        """묶음 시도 하나. 밖에서 할 계산이 남으면 결과를 두고, 그 밖에는 시도가 끝날 때 결과를 비운다."""
        self._used = {}
        try:
            yield
        except NeedsPreparation:
            raise
        except BaseException:
            self.clear()
            raise
        self.clear()

    def clear(self) -> None:
        self._results, self._used, self.seconds = {}, {}, 0.0

    def restart(self) -> None:
        """받아 둔 결과는 두고 처음부터 다시 쓴다. 항목 하나를 묶음 여러 번에 걸쳐 처리할 때 쓴다."""
        self._used = {}

    def remember[T](self, key: Hashable, compute: Callable[[], T]) -> T:
        """가벼운 판단(시간대 확인 등)을 처음 시도 때 정하고 다시 돌 때도 같은 값을 쓴다.

        밖에서 모델을 부르는 동안 시계가 지나가도 처음 시작한 항목은 바로 계산한 경우처럼 끝까지 한다.
        """
        n = self._used.get(key, 0)
        self._used[key] = n + 1
        results = self._results.setdefault(key, [])
        if n < len(results):
            return cast(T, results[n])
        value = compute()
        results.append(value)
        return value

    def get[T](self, key: Hashable, compute: Callable[[], T], *, thread: bool = True) -> T:
        n = self._used.get(key, 0)
        self._used[key] = n + 1
        results = self._results.setdefault(key, [])
        if n < len(results):
            value = results[n]
            if isinstance(value, _Failed):
                raise value.error
            return cast(T, value)

        def work(stop_requested: Callable[[], bool]) -> None:
            started = monotonic()
            try:
                value: Any = (
                    call_with_stop(compute, stop_requested, grace=self.grace) if thread else compute()
                )
            except Exception as exc:  # 트랜잭션 안의 같은 자리에서 다시 낸다
                value = _Failed(exc)
            finally:
                self.seconds += monotonic() - started
            results.append(value)

        raise NeedsPreparation(work, thread=thread)
