"""민감한 요청 값과 예외 메시지를 복제하지 않는 서버 파일 로그."""

from __future__ import annotations

import json
import logging
import threading
import time
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path
from time import perf_counter
from typing import Any

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from mailmgr.app.build.worker import BuildWorker
from mailmgr.core.store import now_utc

logger = logging.getLogger(__name__)


# 상단 배지는 "지금" 상태다. 서버 오류는 이 시간 동안만 보이고, 기록은 server.log에 남는다.
RECENT_ERROR_SECONDS = 30 * 60
# 격리·기록·재시도되는 한 통 실패는 서버 오류가 아니다(설정의 적재 표 "최근 오류"에 보인다).
HANDLED_EVENTS = frozenset({"job_item_exception"})


class RecentErrors(logging.Handler):
    """화면에는 원문·예외 문자열 대신 고정 요약만 전달한다."""

    def __init__(self) -> None:
        super().__init__(logging.ERROR)
        self.items: deque[tuple[float, dict[str, str]]] = deque(maxlen=20)
        self.guard = threading.Lock()

    def emit(self, record: logging.LogRecord) -> None:
        if getattr(record, "safe_event", None) in HANDLED_EVENTS:
            return
        with self.guard:
            self.items.append((time.monotonic(), {"time": now_utc(), "summary": "서버 처리 중 오류 발생"}))

    def latest(self) -> dict[str, str] | None:
        with self.guard:
            if not self.items:
                return None
            at, item = self.items[-1]
            return dict(item) if time.monotonic() - at <= RECENT_ERROR_SECONDS else None


class OncePerFile(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        # uvicorn.error에서 uvicorn으로 전파된 같은 레코드도 파일에는 한 번만 쓴다.
        if getattr(record, "_server_file_seen", False):
            return False
        record._server_file_seen = True
        return True


class SafeFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        # 라이브러리 로그의 메시지·인자·exc_text는 신뢰하지 않는다. 소스 줄도 메일을 포함할 수 있다.
        value: dict[str, Any] = {
            "time": self.formatTime(record),
            "level": record.levelname,
            "logger": record.name,
            "event": getattr(record, "safe_event", "log"),
        }
        for name in ("route", "method", "status", "seconds", "job_id", "build_id", "category", "attempt"):
            if hasattr(record, name):
                value[name] = getattr(record, name)
        if record.exc_info and record.exc_info[0]:
            value["exception"] = record.exc_info[0].__name__
            frames = []
            tb = record.exc_info[2]
            while tb:
                frames.append(
                    {
                        "file": Path(tb.tb_frame.f_code.co_filename).name,
                        "function": tb.tb_frame.f_code.co_name,
                        "line": tb.tb_lineno,
                    }
                )
                tb = tb.tb_next
            value["stack"] = frames
        return json.dumps(value, ensure_ascii=False)


def server_logging(data_dir: Path) -> tuple[TimedRotatingFileHandler, list[tuple[logging.Logger, int]]]:
    folder = data_dir / "logs"
    folder.mkdir(parents=True, exist_ok=True)
    handler = TimedRotatingFileHandler(
        folder / "server.log", when="midnight", backupCount=14, encoding="utf-8", delay=False
    )
    handler.setFormatter(SafeFormatter())
    handler.addFilter(OncePerFile())
    attached = []
    # uvicorn.error/access가 부모로 전파하지 않는 설정도 지원한다.
    for name in ("mailmgr", "uvicorn", "uvicorn.error", "uvicorn.access"):
        target = logging.getLogger(name)
        attached.append((target, target.level))
        target.setLevel(logging.INFO)
        target.addHandler(handler)
    return handler, attached


def close_logging(state: tuple[TimedRotatingFileHandler, list[tuple[logging.Logger, int]]]) -> None:
    handler, attached = state
    for target, level in attached:
        target.removeHandler(handler)
        target.setLevel(level)
    handler.close()


@contextmanager
def log_server(data_dir: Path) -> Iterator[None]:
    state = server_logging(data_dir)
    try:
        logger.info("", extra={"safe_event": "server_starting"})
        yield
    except BaseException:
        logger.exception("", extra={"safe_event": "server_lifespan_exception"})
        raise
    finally:
        logger.info("", extra={"safe_event": "server_stopped"})
        close_logging(state)


class ActivityMiddleware:
    def __init__(self, app: ASGIApp, worker: BuildWorker) -> None:
        self.app, self.worker = app, worker

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path, method = scope["path"], scope["method"]
        if method not in {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"}:
            method = "OTHER"
        if (method == "POST" and path in {"/api/search", "/api/search/enrich"}) or (
            method == "GET"
            and (path == "/api/mailbox" or path.startswith("/api/mailbox/") or path.startswith("/api/mails/"))
        ):
            self.worker.activity()
        started = perf_counter()
        status = 500

        async def counted(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, counted)
        except Exception:
            logger.exception(
                "",
                extra={
                    "safe_event": "request_exception",
                    "route": getattr(scope.get("route"), "path", "unmatched"),
                    "method": method,
                    "status": 500,
                },
            )
            raise
        finally:
            elapsed = perf_counter() - started
            if elapsed > 1:
                logger.warning(
                    "",
                    extra={
                        "safe_event": "slow_request",
                        "route": getattr(scope.get("route"), "path", "unmatched"),
                        "method": method,
                        "status": status,
                        "seconds": round(elapsed, 3),
                    },
                )
