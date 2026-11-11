"""FastAPI 앱 조립. 기능 모듈의 라우터는 각 모듈의 api.py에서 가져와 여기서 붙인다."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import ExitStack, asynccontextmanager

from fastapi import APIRouter, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from mailmgr import __version__
from mailmgr.app.assembly import open_store, viewer_services
from mailmgr.app.build.api import make_router as build_router
from mailmgr.app.build.models import ModelDownloads
from mailmgr.app.build.worker import BuildWorker
from mailmgr.app.config import Settings
from mailmgr.app.mailbox import mailbox_services
from mailmgr.app.observability import ActivityMiddleware, log_server
from mailmgr.app.search_api import make_router as search_router
from mailmgr.app.search_runtime import SearchRuntime
from mailmgr.app.security import LocalOnlyMiddleware
from mailmgr.app.viewer_api import mailbox_router, viewer_settings_router
from mailmgr.app.viewer_api import make_router as viewer_router
from mailmgr.core.jobs import RunLock
from mailmgr.core.store import Store
from mailmgr.features.attachments.office import clean_office_temp
from mailmgr.features.triage.api import make_router as triage_router


def create_app(settings: Settings) -> FastAPI:
    # 제어 API의 연결은 루프 소유, 무거운 조회는 요청 스레드에서 별도 연결을 연다.
    holder: dict[str, Store] = {}
    search_runtime = SearchRuntime(settings)
    worker = BuildWorker(settings)
    worker.runtime = search_runtime
    downloads = ModelDownloads()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        with RunLock(settings.data_dir), log_server(settings.data_dir), ExitStack() as cleanup:
            clean_office_temp(settings.data_dir)
            holder["store"] = app.state.store = open_store(settings.data_dir)
            cleanup.callback(holder["store"].close)
            cleanup.callback(search_runtime.close)
            app.state.worker = worker
            worker.start()
            cleanup.callback(worker.close)
            search_runtime.start_warmup()
            try:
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

    api = APIRouter(prefix="/api")

    @api.get("/health")
    def health() -> dict[str, object]:
        return {"status": "ok", "version": __version__, "search_warmup": search_runtime.warmup_status()}

    app.include_router(api)
    app.include_router(triage_router(lambda: holder["store"]))
    app.include_router(build_router(lambda: holder["store"], lambda: worker, downloads, settings))
    app.include_router(search_router(lambda: holder["store"], search_runtime))
    app.include_router(viewer_router(lambda: holder["store"], viewer_services))
    app.include_router(mailbox_router(lambda: holder["store"], mailbox_services))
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
        async def mail_page(mid: int, aid: int | None = None) -> FileResponse:
            return FileResponse(settings.web_dist / "index.html")

        app.mount("/", StaticFiles(directory=settings.web_dist, html=True), name="web")

    app.add_middleware(ActivityMiddleware, worker=worker)
    app.add_middleware(
        LocalOnlyMiddleware,
        allowed_hosts=settings.allowed_hosts,
        allowed_origins=settings.allowed_origins,
    )
    return app
