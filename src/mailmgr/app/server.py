"""FastAPI 앱 조립. 기능 모듈의 라우터는 각 모듈의 api.py에서 가져와 여기서 붙인다."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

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
from mailmgr.app.search_api import make_router as search_router
from mailmgr.app.search_runtime import SearchRuntime
from mailmgr.app.security import LocalOnlyMiddleware
from mailmgr.app.viewer_api import mailbox_router
from mailmgr.app.viewer_api import make_router as viewer_router
from mailmgr.core.jobs import RunLock
from mailmgr.core.store import Store
from mailmgr.features.attachments.office import clean_office_temp
from mailmgr.features.triage.api import make_router as triage_router


def create_app(settings: Settings) -> FastAPI:
    # SQLite 연결은 만든 스레드에서만 쓸 수 있다. 저장소는 이벤트 루프 스레드에서 열고, 저장소를 쓰는
    # 엔드포인트는 async로 둬 같은 스레드에서 돈다(1인용이라 짧은 쓰기가 루프를 잠깐 막아도 괜찮다).
    holder: dict[str, Store] = {}
    search_runtime = SearchRuntime(settings)
    worker = BuildWorker(settings)
    worker.runtime = search_runtime
    downloads = ModelDownloads()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        with RunLock(settings.data_dir):
            clean_office_temp(settings.data_dir)
            holder["store"] = app.state.store = open_store(settings.data_dir)
            worker.start()
            try:
                yield
            finally:
                worker.close()
                search_runtime.close()
                holder.pop("store").close()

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
    def health() -> dict[str, str]:
        return {"status": "ok", "version": __version__}

    app.include_router(api)
    app.include_router(triage_router(lambda: holder["store"]))
    app.include_router(build_router(lambda: holder["store"], lambda: worker, downloads, settings))
    app.include_router(search_router(lambda: holder["store"], search_runtime))
    app.include_router(viewer_router(lambda: holder["store"], viewer_services))
    app.include_router(mailbox_router(lambda: holder["store"], mailbox_services))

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

    app.add_middleware(
        LocalOnlyMiddleware,
        allowed_hosts=settings.allowed_hosts,
        allowed_origins=settings.allowed_origins,
    )
    return app
