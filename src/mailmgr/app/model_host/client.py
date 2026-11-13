"""여러 서버 스레드와 한 spawn 자식을 잇는 요청 짝짓기·수명 관리."""

from __future__ import annotations

import atexit
import logging
import multiprocessing
import sys
import threading
from collections import deque
from concurrent.futures import Future
from contextlib import suppress
from multiprocessing.connection import _ConnectionBase
from multiprocessing.process import BaseProcess
from pathlib import Path
from time import monotonic
from typing import Any, Literal

from mailmgr.app.model_host.worker import BackendFactory, run_child
from mailmgr.core.jobs.interrupt import (
    STOP_GRACE_SECONDS,
    JobInterrupted,
    abandoned_call,
    job_stop_requested,
)

Lane = Literal["dialogue", "ingest"]
logger = logging.getLogger(__name__)


class ModelProcessLost(RuntimeError):
    """모델 프로세스가 종료되거나 상태 확인에 응답하지 않았다."""


class ModelOperationError(RuntimeError):
    def __init__(self, kind: str) -> None:
        self.kind = kind
        super().__init__(f"모델 연산 실패 ({kind})")


def _windows_job(pid: int) -> Any:
    if sys.platform != "win32":
        return None
    import win32api
    import win32con
    import win32job

    # types-pywin32의 이 세 API는 실제 PyHANDLE 반환형이 빠져 있다.
    job_api: Any = win32job
    api: Any = win32api
    job = job_api.CreateJobObject(None, "")
    try:
        info = win32job.QueryInformationJobObject(job, win32job.JobObjectExtendedLimitInformation)
        info["BasicLimitInformation"]["LimitFlags"] = win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        win32job.SetInformationJobObject(job, win32job.JobObjectExtendedLimitInformation, info)
        process = api.OpenProcess(win32con.PROCESS_SET_QUOTA | win32con.PROCESS_TERMINATE, False, pid)
        try:
            win32job.AssignProcessToJobObject(job, process)
        finally:
            process.Close()
    except BaseException:
        job.Close()
        raise
    return job


class ModelHost:
    def __init__(
        self,
        data_dir: Path,
        *,
        factory: BackendFactory | None = None,
        options: dict[str, Any] | None = None,
        heartbeat_interval: float = 10,
        unresponsive_seconds: float = 30,
        shutdown_seconds: float = 3,
        gpu_release_seconds: float = 5,
    ) -> None:
        self.data_dir, self.factory = data_dir, factory
        self.options = dict(options or {})
        self.heartbeat_interval, self.unresponsive_seconds = heartbeat_interval, unresponsive_seconds
        self.shutdown_seconds = shutdown_seconds
        self.gpu_release_seconds = gpu_release_seconds
        self._guard = threading.RLock()
        self._send_guard = threading.Lock()
        self._changed = threading.Condition(self._guard)
        self._process: BaseProcess | None = None
        self._pipe: _ConnectionBase[Any, Any] | None = None
        self._job: Any = None
        self._generation = 0
        self._started_at = monotonic()
        self._number = 0
        self._pending: dict[int, tuple[int, Future[Any]]] = {}
        self._deaths: deque[float] = deque()
        self._closed = False
        self._state = "starting"
        self._detail: dict[str, Any] = {}
        self._monitor_stop = threading.Event()
        self._monitor: threading.Thread | None = None
        atexit.register(self.close)

    @property
    def pid(self) -> int | None:
        with self._guard:
            return self._process.pid if self._process is not None else None

    @property
    def state(self) -> str:
        with self._guard:
            return self._state

    def status(self) -> dict[str, Any]:
        with self._guard:
            return {"state": self._state, "pid": self.pid, **self._detail}

    def start(self) -> None:
        with self._guard:
            if self._closed or self._state == "failed":
                raise ModelProcessLost("모델 프로세스를 사용할 수 없습니다")
            if self._process is not None:
                return
            context = multiprocessing.get_context("spawn")
            parent, child = context.Pipe()
            gate = context.Event()
            process = context.Process(
                target=run_child,
                args=(child, gate, self.factory, dict(self.options), self.data_dir),
                name="mailmgr-model",
                daemon=True,
            )
            self._generation += 1
            generation = self._generation
            self._state = "restarting" if generation > 1 else "starting"
            self._detail = {}
            try:
                process.start()
                if process.pid is None:
                    raise OSError("spawn failed")
                self._job = _windows_job(process.pid)
                self._process, self._pipe = process, parent
                self._started_at = monotonic()
                gate.set()
            except BaseException:
                if process.pid is not None and process.is_alive():
                    process.terminate()
                    process.join(1)
                parent.close()
                self._record_death()
                raise ModelProcessLost("모델 프로세스를 시작하지 못했습니다") from None
            finally:
                child.close()
            threading.Thread(
                target=self._receive, args=(generation, parent), name="mailmgr-model-reader", daemon=True
            ).start()
            if self._monitor is None:
                self._monitor = threading.Thread(target=self._watch, name="mailmgr-model-watch", daemon=True)
                self._monitor.start()

    def _record_death(self) -> None:
        now = monotonic()
        self._deaths.append(now)
        while self._deaths and now - self._deaths[0] > 300:
            self._deaths.popleft()
        self._state = "failed" if len(self._deaths) >= 3 else "restarting"
        self._detail = {"error": "model_process_lost"}
        logger.error("", extra={"safe_event": "model_process_lost"})

    def _lost(self, generation: int, *, crash: bool = True) -> None:
        with self._guard:
            if generation != self._generation or self._process is None:
                return
            process, pipe, job = self._process, self._pipe, self._job
            self._process, self._pipe, self._job = None, None, None
            if not self._closed and crash:
                self._record_death()
            elif not self._closed:
                self._state, self._detail = "restarting", {}
            for number, (owner, future) in list(self._pending.items()):
                if owner == generation:
                    self._pending.pop(number)
                    future.set_exception(ModelProcessLost("모델 프로세스 연결이 끊겼습니다"))
            self._changed.notify_all()
        if process.is_alive():
            process.terminate()
        process.join(timeout=1)
        if pipe is not None:
            pipe.close()
        if job is not None:
            job.Close()

    def _receive(self, generation: int, pipe: _ConnectionBase[Any, Any]) -> None:
        try:
            while True:
                response = pipe.recv()
                with self._guard:
                    if generation != self._generation:
                        return
                    if response[0] == "state":
                        self._detail.update(response[1])
                        if response[1].get("warmup") in {"ready", "failed"}:
                            self._state = "failed" if response[1]["warmup"] == "failed" else "ready"
                        self._changed.notify_all()
                        continue
                    number, ok, value = response
                    request = self._pending.pop(number, None)
                    if request is not None:
                        if ok:
                            request[1].set_result(value)
                        else:
                            request[1].set_exception(ModelOperationError(value))
        except (EOFError, OSError, TypeError):
            pass
        finally:
            self._lost(generation)

    def submit(
        self, operation: str, *args: Any, lane: Lane = "dialogue", **kwargs: Any
    ) -> tuple[int, Future[Any]]:
        self.start()
        with self._guard:
            if self._pipe is None or self._closed:
                raise ModelProcessLost("모델 프로세스 연결이 끊겼습니다")
            self._number += 1
            number, generation = self._number, self._generation
            future: Future[Any] = Future()
            self._pending[number] = generation, future
            pipe = self._pipe
        try:
            if pipe is None:
                raise OSError("closed")
            with self._send_guard:
                pipe.send((number, lane, operation, args, kwargs))
        except (OSError, EOFError):
            self._lost(generation)
        return number, future

    def cancel(self, number: int) -> None:
        with self._guard:
            request = self._pending.pop(number, None)
            pipe = self._pipe
            if request is None or pipe is None:
                return
        request[1].set_exception(JobInterrupted())
        try:
            with self._send_guard:
                pipe.send((0, "ingest", "cancel", (number,), {}))
        except (OSError, EOFError):
            pass

    def call(self, operation: str, *args: Any, lane: Lane = "dialogue", **kwargs: Any) -> Any:
        abandoned = abandoned_call()
        stop = job_stop_requested()
        since: float | None = None
        if abandoned is not None and abandoned.is_set():
            raise JobInterrupted()
        number, future = self.submit(operation, *args, lane=lane, **kwargs)
        while True:
            try:
                return future.result(timeout=0.05)
            except TimeoutError:
                if abandoned is not None and abandoned.is_set():
                    self.cancel(number)
                    raise JobInterrupted() from None
                if lane == "ingest" and stop is not None and stop():
                    since = monotonic() if since is None else since
                    if monotonic() - since >= STOP_GRACE_SECONDS:
                        self.cancel(number)
                        raise JobInterrupted() from None
                else:
                    since = None

    def wait_query(self, seconds: float = 2) -> bool:
        deadline = monotonic() + seconds
        with self._changed:
            while not self._detail.get("query_ready"):
                if self._process is None or self._state == "failed" or self._closed:
                    return False
                remaining = deadline - monotonic()
                if remaining <= 0:
                    return False
                self._changed.wait(remaining)
            return True

    def _watch(self) -> None:
        last_pong = monotonic()
        previous_generation = 0
        while not self._monitor_stop.wait(self.heartbeat_interval):
            with self._guard:
                if self._process is None or self._state == "failed":
                    continue
                generation = self._generation
            if generation != previous_generation:
                last_pong, previous_generation = self._started_at, generation
            try:
                if monotonic() - last_pong >= self.unresponsive_seconds:
                    raise TimeoutError
                _, future = self.submit("ping")

                def pong(result: Future[Any], owner: int = generation) -> None:
                    nonlocal last_pong
                    with self._guard:
                        if owner == self._generation and not result.exception():
                            last_pong = monotonic()
                            self._detail.update(result.result())

                future.add_done_callback(pong)
            except (TimeoutError, ModelProcessLost):
                self._lost(generation)
                with suppress(ModelProcessLost):
                    self.start()

    def restart(self) -> None:
        with self._guard:
            generation = self._generation
        self._lost(generation, crash=False)
        self.start()

    def unload_gpu(self, component: str) -> None:
        """GPU 임대의 내리기 콜백. 응답과 실제 메모리 반환을 5초 안에 확인한다."""
        from mailmgr.app.gpu import gpu_memory

        pid = self.pid
        if pid is None:
            return
        loaded = bool(self.status().get(f"{component}_loaded"))
        before = (
            gpu_memory({pid}, reserved_gb=float(self.status().get("gpu_reserved_gb", 0))) if loaded else None
        )
        number, future = self.submit(f"{component}.unload")
        deadline = monotonic() + self.gpu_release_seconds
        try:
            future.result(timeout=max(0, deadline - monotonic()))
            if not loaded or before is None:
                return
            while monotonic() < deadline:
                after = gpu_memory({pid}, reserved_gb=float(self.status().get("gpu_reserved_gb", 0)))
                if after is None or after[0] > before[0] + 0.01 or after[1] < before[1] - 0.01:
                    return
                if self._monitor_stop.wait(0.1):
                    return
        except ModelProcessLost:
            return  # 자식이 이미 끝났으면 OS가 GPU 메모리를 회수한다.
        except (TimeoutError, ModelOperationError):
            self.cancel(number)
        self.restart()

    def retry(self) -> None:
        with self._guard:
            self._deaths.clear()
            self._state = "restarting"
        self.restart()

    def close(self) -> None:
        atexit.unregister(self.close)
        with self._guard:
            if self._closed:
                return
            self._closed = True
            self._monitor_stop.set()
            process, pipe = self._process, self._pipe
            generation = self._generation
        if pipe is not None and process is not None:

            def shutdown() -> None:
                with suppress(OSError, EOFError), self._send_guard:
                    pipe.send((0, "dialogue", "shutdown", (), {}))

            # 큰 요청을 보내던 스레드가 막혔어도 정상 종료의 3초 한도는 지킨다.
            threading.Thread(target=shutdown, name="mailmgr-model-shutdown", daemon=True).start()
            process.join(timeout=self.shutdown_seconds)
            self._lost(generation)
        with self._changed:
            self._changed.notify_all()
