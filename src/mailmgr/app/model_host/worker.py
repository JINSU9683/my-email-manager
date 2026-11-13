"""spawn 진입점. 모델 구현의 생성과 무거운 import는 이 자식 안에서만 한다."""

from __future__ import annotations

import logging
import os
import queue
import sys
import threading
from collections.abc import Callable
from multiprocessing.connection import _ConnectionBase
from pathlib import Path
from time import monotonic
from typing import Any, Protocol


class Backend(Protocol):
    def warmup(self, event: Callable[[dict[str, Any]], None]) -> None: ...
    def execute(self, operation: str, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any: ...
    def status(self) -> dict[str, Any]: ...


BackendFactory = Callable[[dict[str, Any]], Backend]


class _SafeStream:
    """라이브러리 출력도 JSON 사건으로 기록하되 원문은 절대 복제하지 않는다."""

    encoding = "utf-8"

    def __init__(self, name: str) -> None:
        self.name = name

    def write(self, value: str) -> int:
        if value.strip():
            logging.getLogger("mailmgr.model").info("", extra={"safe_event": self.name})
        return len(value)

    def flush(self) -> None:
        pass

    def isatty(self) -> bool:
        return False


def _redirect_native_stream(descriptor: int, event: str) -> None:
    """C 확장의 fd 직접 출력도 원문을 보관하지 않고 같은 JSON 로그로 보낸다."""
    reader, writer = os.pipe()
    os.dup2(writer, descriptor)
    os.close(writer)

    def drain() -> None:
        try:
            while os.read(reader, 4096):
                logging.getLogger("mailmgr.model").info("", extra={"safe_event": event})
        except OSError:
            pass
        finally:
            os.close(reader)

    threading.Thread(target=drain, name=f"model-stream-{descriptor}", daemon=True).start()


def run_child(
    pipe: _ConnectionBase[Any, Any],
    gate: Any,
    factory: BackendFactory | None,
    options: dict[str, Any],
    data_dir: Path,
) -> None:
    # 부모가 작업 개체에 배정하기 전에 죽었으면 고아로 남지 않는다.
    if not gate.wait(5):
        return
    # 모델 호스트는 이미 내려받은 로컬 모델만 쓴다. 다운로드는 별도 UI 작업이다.
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    from mailmgr.app.log_formatter import SafeFormatter

    folder = data_dir / "logs"
    folder.mkdir(parents=True, exist_ok=True)
    handler = logging.FileHandler(folder / "model.log", encoding="utf-8")
    handler.setFormatter(SafeFormatter())
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(logging.INFO)
    _redirect_native_stream(1, "model_stdout")
    _redirect_native_stream(2, "model_stderr")
    sys.stdout, sys.stderr = _SafeStream("model_stdout"), _SafeStream("model_stderr")
    log = logging.getLogger("mailmgr.model")
    send_guard = threading.Lock()
    stopped = threading.Event()

    def send(value: Any) -> None:
        with send_guard:
            try:
                pipe.send(value)
            except (EOFError, OSError):
                stopped.set()

    def event(value: dict[str, Any]) -> None:
        send(("state", value))

    try:
        if factory is None:
            from mailmgr.app.model_host.local import LocalBackend

            backend: Backend = LocalBackend(options)
        else:
            backend = factory(options)
        lanes: dict[str, queue.Queue[Any]] = {"dialogue": queue.Queue(), "ingest": queue.Queue()}
        cancelled: set[int] = set()
        queued: set[int] = set()
        queue_guard = threading.Lock()

        def work(lane: str) -> None:
            while not stopped.is_set():
                request = lanes[lane].get()
                if request is None:
                    return
                number, operation, args, kwargs = request
                with queue_guard:
                    queued.discard(number)
                    if number in cancelled:
                        cancelled.remove(number)
                        continue
                started = monotonic()
                succeeded = False
                try:
                    if operation == "warmup":
                        backend.warmup(event)
                        result = None
                    else:
                        result = backend.execute(operation, args, kwargs)
                    event(backend.status())
                    send((number, True, result))
                    succeeded = True
                except Exception as exc:
                    # 예외 문자열에는 메일 내용이 들어 있을 수 있다. 종류만 보낸다.
                    send((number, False, type(exc).__name__))
                    log.exception("", extra={"safe_event": "model_operation_failed"})
                    if operation == "warmup":
                        event({"warmup": "failed", **backend.status()})
                finally:
                    name = (
                        "model_ready"
                        if succeeded and operation == "warmup"
                        else "model_unloaded"
                        if succeeded and operation.endswith(".unload")
                        else "model_loaded"
                        if succeeded and operation in {"embedding.preload", "embedding.preload_query"}
                        else "model_operation"
                    )
                    log.info(
                        "",
                        extra={"safe_event": name, "category": operation, "seconds": monotonic() - started},
                    )

        # 최초 예열은 적재 차선에서, Kiwi → 토크나이저 → CPU 사본 순서다.
        log.info("", extra={"safe_event": "model_started"})
        lanes["ingest"].put((0, "warmup", (), {}))
        for lane in lanes:
            threading.Thread(target=work, args=(lane,), name=f"model-{lane}", daemon=True).start()
        while not stopped.is_set():
            number, lane, operation, args, kwargs = pipe.recv()
            if operation == "shutdown":
                send((number, True, None))
                break
            if operation == "ping":
                send((number, True, backend.status()))
            elif operation == "cancel":
                with queue_guard:
                    if args[0] in queued:
                        cancelled.add(args[0])
            else:
                with queue_guard:
                    queued.add(number)
                lanes[lane].put((number, operation, args, kwargs))
    except (EOFError, OSError):
        pass
    except Exception:
        log.exception("", extra={"safe_event": "model_start_failed"})
        event({"warmup": "failed"})
    finally:
        stopped.set()
        pipe.close()
        log.info("", extra={"safe_event": "model_stopped"})
        handler.close()
