"""FastAPI 앱 조립. 기능 모듈의 라우터는 각 모듈의 api.py에서 가져와 여기서 붙인다."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import APIRouter, FastAPI
from fastapi.staticfiles import StaticFiles

from mailmgr import __version__
from mailmgr.app.assembly import open_store
from mailmgr.app.config import Settings
from mailmgr.app.security import LocalOnlyMiddleware
from mailmgr.core.store import Store
from mailmgr.features.triage.api import make_router as triage_router


def create_app(settings: Settings) -> FastAPI:
    # SQLite 연결은 만든 스레드에서만 쓸 수 있다. 저장소는 이벤트 루프 스레드에서 열고, 저장소를 쓰는
    # 엔드포인트는 async로 둬 같은 스레드에서 돈다(1인용이라 짧은 쓰기가 루프를 잠깐 막아도 괜찮다).
    holder: dict[str, Store] = {}

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        holder["store"] = app.state.store = open_store(settings.data_dir)
        try:
            yield
        finally:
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

    # 빌드한 React 화면이 있으면 같은 주소에서 제공한다(개발 중에는 Vite 개발 서버를 쓴다).
    if (settings.web_dist / "index.html").is_file():
        app.mount("/", StaticFiles(directory=settings.web_dist, html=True), name="web")

    app.add_middleware(
        LocalOnlyMiddleware,
        allowed_hosts=settings.allowed_hosts,
        allowed_origins=settings.allowed_origins,
    )
    return app
