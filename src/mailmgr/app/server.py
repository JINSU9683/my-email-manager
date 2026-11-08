"""FastAPI 앱 조립. 기능 모듈의 라우터는 각 모듈의 api.py에서 가져와 여기서 붙인다."""

from __future__ import annotations

from fastapi import APIRouter, FastAPI
from fastapi.staticfiles import StaticFiles

from mailmgr import __version__
from mailmgr.app.config import Settings
from mailmgr.app.security import LocalOnlyMiddleware


def create_app(settings: Settings) -> FastAPI:
    app = FastAPI(title="mailmgr", version=__version__, docs_url=None, redoc_url=None, openapi_url=None)

    api = APIRouter(prefix="/api")

    @api.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok", "version": __version__}

    app.include_router(api)

    # 빌드한 React 화면이 있으면 같은 주소에서 제공한다(개발 중에는 Vite 개발 서버를 쓴다).
    if (settings.web_dist / "index.html").is_file():
        app.mount("/", StaticFiles(directory=settings.web_dist, html=True), name="web")

    app.add_middleware(
        LocalOnlyMiddleware,
        allowed_hosts=settings.allowed_hosts,
        allowed_origins=settings.allowed_origins,
    )
    return app
