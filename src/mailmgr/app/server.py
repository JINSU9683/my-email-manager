"""FastAPI 앱 조립. 기능 모듈의 라우터는 각 모듈의 api.py에서 가져와 여기서 붙인다."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import signal
import time
from collections.abc import AsyncIterator, Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, asynccontextmanager
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from fastapi import APIRouter, BackgroundTasks, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from mailmgr import __version__
from mailmgr.app.assembly import open_store, viewer_services
from mailmgr.app.build.api import make_router as build_router
from mailmgr.app.build.cache import DEFAULT_SUMMARY_CACHE_TTL
from mailmgr.app.build.models import ModelDownloads
from mailmgr.app.build.worker import BuildWorker, enqueue
from mailmgr.app.cards import card_services
from mailmgr.app.config import Settings
from mailmgr.app.llm_api import make_router as llm_router
from mailmgr.app.loop_watch import watch_loop
from mailmgr.app.mailbox import mailbox_services
from mailmgr.app.observability import ActivityMiddleware, RecentErrors, log_server
from mailmgr.app.people_api import make_router as people_router
from mailmgr.app.profile_api import make_router as profile_router
from mailmgr.app.qa import build_judge, build_runner
from mailmgr.app.qa_api import make_router as qa_router
from mailmgr.app.qa_eval_api import make_router as qa_eval_router
from mailmgr.app.quote_failures_api import make_router as quote_failures_router
from mailmgr.app.reset_api import reset_router
from mailmgr.app.search_api import make_router as search_router
from mailmgr.app.search_runtime import SearchRuntime
from mailmgr.app.security import LocalOnlyMiddleware
from mailmgr.app.thread_merge_api import make_router as thread_merge_router
from mailmgr.app.viewer_api import cards_router, mailbox_router, viewer_settings_router
from mailmgr.app.viewer_api import make_router as viewer_router
from mailmgr.core.config import ConfigBrokenError
from mailmgr.core.jobs import RunLock
from mailmgr.core.llm.config import list_stages
from mailmgr.core.store import Store
from mailmgr.features.attachments.office import clean_office_temp
from mailmgr.features.triage.api import make_router as triage_router
from mailmgr.features.triage.user_rules import load_rules


def _config_stamp(directory: Path) -> tuple[tuple[str, int, int], ...]:
    stamps = []
    for path in directory.rglob("*"):
        if path.suffix not in {".yaml", ".md"}:
            continue
        try:
            stat = path.stat()
        except FileNotFoundError:  # 편집기의 원자적 교체와 겹치면 다음 확인 때 다시 본다.
            continue
        stamps.append((str(path), stat.st_mtime_ns, stat.st_size))
    return tuple(sorted(stamps))


NO_CACHE = "no-cache"
IMMUTABLE = "public, max-age=31536000, immutable"


def _request_shutdown() -> None:
    """uvicorn이 Ctrl+C와 같은 정상 종료(작업 스레드 멈춤·연결 닫기)를 하게 한다."""
    signal.raise_signal(signal.SIGINT)


def _start_after_reset(store: Store) -> None:
    """초기화로 바꾼 새 데이터 폴더면 처음 가져오기를 한 번 넣는다(가져오기 초기화 설계 "흐름 3")."""
    if store.writer.execute("SELECT 1 FROM setting WHERE key='reset.start_initial'").fetchone() is None:
        return
    enqueue(store, "initial")
    with store.batch() as conn:
        conn.execute("DELETE FROM setting WHERE key='reset.start_initial'")


class WebFiles(StaticFiles):
    """빌드한 화면. index.html은 매번 다시 확인하고, 이름에 해시가 든 assets/는 오래 둔다.

    캐시 머리글이 없으면 브라우저가 옛 index.html을 스스로 오래 써서 앱을 고친 뒤에도 옛 화면이 떴다
    (2026-11-26 e2e). assets/ 파일 이름은 빌드마다 내용 해시로 바뀌므로 오래 둬도 된다.
    """

    def file_response(self, full_path: Any, stat_result: Any, scope: Any, status_code: int = 200) -> Response:
        response = super().file_response(full_path, stat_result, scope, status_code)
        path = str(scope.get("path", ""))
        response.headers["Cache-Control"] = IMMUTABLE if path.startswith("/assets/") else NO_CACHE
        return response


def create_app(
    settings: Settings,
    *,
    build_cache_ttl: float = DEFAULT_SUMMARY_CACHE_TTL,
    build_cache_clock: Callable[[], float] = time.monotonic,
) -> FastAPI:
    # 이 저장소의 연결은 시작·종료만 쓴다. 요청은 요청 스레드에서 따로 연 연결을 쓴다(응답성 지침).
    holder: dict[str, Store] = {}
    search_runtime = SearchRuntime(settings)
    worker = BuildWorker(settings)
    worker.runtime = search_runtime
    downloads = ModelDownloads()
    errors = RecentErrors()
    config_stamp: tuple[tuple[str, int, int], ...] | None = None
    config_errors: list[dict[str, object]] = []
    config_version = ""
    # 다시 켜면(업그레이드 포함) 패키지 기본값이 바뀔 수 있어 화면이 기억한 설정 읽기를 버리게 한다.
    started = f"{os.getpid()}:{time.time_ns()}"

    def health_config_errors() -> tuple[list[dict[str, object]], str]:
        nonlocal config_stamp, config_errors, config_version
        config = holder["store"].config
        stamp = _config_stamp(config.config_dir)
        if stamp != config_stamp:
            load_rules(config)
            list_stages(config)
            config_errors = [asdict(error) for error in config.errors()]
            config_version = hashlib.sha256(repr((started, stamp)).encode()).hexdigest()[:16]
            config_stamp = stamp
        return config_errors, config_version

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        with RunLock(settings.data_dir), log_server(settings.data_dir), ExitStack() as cleanup:
            for name in ("mailmgr", "uvicorn.error"):
                target = logging.getLogger(name)
                target.addHandler(errors)
                cleanup.callback(target.removeHandler, errors)
            clean_office_temp(settings.data_dir)
            holder["store"] = app.state.store = open_store(settings.data_dir, settings.config_dir)
            cleanup.callback(holder["store"].close)
            _start_after_reset(holder["store"])
            # 상태 확인은 5초마다 오므로 연결 하나를 계속 쓴다. SQLite 연결은 연 스레드에서만 쓸 수 있어
            # 전용 스레드 하나에 둔다(이벤트 루프를 막지 않고, 요청 스레드가 모두 바빠도 답한다).
            health_thread = app.state.health_thread = ThreadPoolExecutor(1, "mailmgr-health")
            cleanup.callback(health_thread.shutdown)
            app.state.health_reader = health_thread.submit(holder["store"].reader).result()
            cleanup.callback(lambda: health_thread.submit(app.state.health_reader.close).result())
            cleanup.callback(search_runtime.close)
            app.state.worker = worker
            worker.start()
            cleanup.callback(worker.close)
            app.state.qa_runner = build_runner(
                settings, search_runtime, config=holder["store"].config, activity=worker.activity
            )
            cleanup.callback(app.state.qa_runner.close)
            search_runtime.start_warmup()
            try:
                with watch_loop():
                    yield
            finally:
                holder.pop("store")

    app = FastAPI(
        title="mailmgr",
        version=__version__,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )

    def request_shutdown() -> None:
        """CLI가 띄운 서버는 종료 표시로 끝낸다(SIGINT는 종료 코드가 Ctrl+C가 되어 cmd가 묻는다)."""
        server = getattr(app.state, "server", None)
        if server is not None:
            server.should_exit = True
        else:
            _request_shutdown()

    app.state.request_shutdown = request_shutdown

    def request_restart() -> None:
        """종료 코드 75로 끝내 serve.cmd가 다시 켜게 한다. CLI가 아니면(시험 등) 정상 종료만 한다."""
        app.state.restart_requested = True
        app.state.request_shutdown()

    app.state.request_restart = request_restart

    api = APIRouter(prefix="/api")

    @api.get("/ping")
    async def ping() -> dict[str, bool]:
        """파일·DB·요청 스레드를 쓰지 않는 답. 진단이 이벤트 루프의 응답성만 잴 때 부른다."""
        return {"ok": True}

    @api.get("/health")
    async def health() -> dict[str, object]:
        return await asyncio.get_running_loop().run_in_executor(app.state.health_thread, read_health)

    def read_health() -> dict[str, object]:
        with app.state.health_reader as conn:
            row = conn.execute(
                "SELECT id,state,pause_reason FROM build"
                " WHERE state IN ('running','queued','paused','failed')"
                " ORDER BY CASE state WHEN 'running' THEN 0 WHEN 'paused' THEN 1"
                " WHEN 'queued' THEN 2 ELSE 3 END,id DESC LIMIT 1"
            ).fetchone()
            build = dict(row) if row else None
            if build:
                step = conn.execute(
                    "SELECT s.kind,j.progress_done,j.progress_total FROM build_step s"
                    " LEFT JOIN job j ON j.id=s.job_id WHERE s.build_id=?"
                    " AND (j.state IS NULL OR j.state!='done') ORDER BY s.seq LIMIT 1",
                    (build["id"],),
                ).fetchone()
                build.update(
                    dict(step) if step else {"kind": None, "progress_done": 0, "progress_total": None}
                )
                activity = worker.activity_status()
                seconds = activity["resume_in_seconds"] if build["pause_reason"] == "user_active" else 0
                build["resume_in_seconds"] = seconds
                build["cancelling"] = worker.cancelling(build["id"])
                build["resume_at"] = (
                    (datetime.now(UTC) + timedelta(seconds=seconds)).isoformat() if seconds else None
                )
            # 마지막으로 끝난 적재가 실패했을 때만 보인다. 뒤에 성공한 적재가 있으면 지난 일이다.
            last = conn.execute(
                "SELECT state,COALESCE(finished_at,created_at) FROM build"
                " WHERE state IN ('done','failed','cancelled') ORDER BY id DESC LIMIT 1"
            ).fetchone()
            failure = (last[1],) if last and last[0] == "failed" else None
        recent_error = errors.latest()
        if failure and (recent_error is None or failure[0] > recent_error["time"]):
            recent_error = {"time": failure[0], "summary": "가져오기 실행 실패"}
        config_errors, config_version = health_config_errors()
        return {
            "config_errors": config_errors,
            # 설정 폴더(.yaml·.md)가 바뀌면 달라진다. 화면은 이 값으로 기억한 설정 읽기를 버린다.
            "config_version": config_version,
            "status": "ok",
            "connected": True,
            "version": __version__,
            "recent_error": recent_error,
            "search_warmup": search_runtime.warmup_status(),
            "build": build,
        }

    @api.post("/server/shutdown")
    def shutdown(background: BackgroundTasks) -> dict[str, object]:
        # serve.cmd가 다시 켜기 전에 부른다. 응답을 보낸 뒤 uvicorn 정상 종료(SIGINT)를 탄다.
        background.add_task(app.state.request_shutdown)
        return {"pid": os.getpid()}

    @api.get("/settings/config")
    def config_status() -> dict[str, object]:
        config = holder["store"].config
        load_rules(config)
        list_stages(config)
        return dict(config_dir=str(config.config_dir), errors=[asdict(error) for error in config.errors()])

    @app.exception_handler(ConfigBrokenError)
    async def broken_config(request: Request, exc: ConfigBrokenError) -> JSONResponse:
        return JSONResponse(
            status_code=409, content={"detail": "설정 파일 오류를 먼저 고치세요. 파일을 덮어쓰지 않았습니다."}
        )

    app.include_router(api)
    app.include_router(quote_failures_router(lambda: holder["store"], lambda: worker))
    app.include_router(triage_router(lambda: holder["store"]))
    app.include_router(thread_merge_router(lambda: holder["store"]))
    app.include_router(reset_router(lambda: holder["store"], settings, lambda: app.state.request_restart()))
    app.include_router(
        build_router(
            lambda: holder["store"],
            lambda: worker,
            downloads,
            settings,
            summary_cache_ttl=build_cache_ttl,
            summary_cache_clock=build_cache_clock,
        )
    )
    app.include_router(llm_router(lambda: holder["store"]))
    app.include_router(people_router(lambda: holder["store"], search_runtime))
    app.include_router(profile_router(lambda: holder["store"]))
    app.include_router(qa_router(lambda: holder["store"], lambda: app.state.qa_runner))
    app.include_router(
        qa_eval_router(
            lambda: holder["store"],
            lambda: app.state.qa_runner,
            lambda: build_judge(settings.data_dir, holder["store"].config, search_runtime.lease),
        )
    )
    app.include_router(search_router(lambda: holder["store"], search_runtime))
    app.include_router(viewer_router(lambda: holder["store"], viewer_services))
    app.include_router(mailbox_router(lambda: holder["store"], mailbox_services))
    app.include_router(cards_router(lambda: holder["store"], card_services))
    app.include_router(viewer_settings_router(lambda: holder["store"]))

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        # FastAPI 기본 응답의 input/ctx에 endpoint 키가 들어갈 수 있다.
        return JSONResponse(
            status_code=422,
            content={
                "detail": [
                    {"loc": error["loc"], "type": error["type"], "msg": "입력 형식을 확인하세요"}
                    for error in exc.errors()
                ]
            },
        )

    # 빌드한 React 화면이 있으면 같은 주소에서 제공한다(개발 중에는 Vite 개발 서버를 쓴다).
    if (settings.web_dist / "index.html").is_file():

        @app.get("/mail/{mid:int}")
        @app.get("/mail/{mid:int}/attachment/{aid:int}")
        def mail_page(mid: int, aid: int | None = None) -> FileResponse:
            return FileResponse(settings.web_dist / "index.html", headers={"Cache-Control": NO_CACHE})

        app.mount("/", WebFiles(directory=settings.web_dist, html=True), name="web")

    app.add_middleware(ActivityMiddleware, worker=worker)
    app.add_middleware(
        LocalOnlyMiddleware,
        allowed_hosts=settings.allowed_hosts,
        allowed_origins=settings.allowed_origins,
    )
    return app
