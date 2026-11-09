"""메일 뷰어의 읽기 전용 API. Host·Origin 검사는 앱 공통 미들웨어를 거친다."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import HTMLResponse, PlainTextResponse, Response

from mailmgr.core.ports import MailFile, MailView
from mailmgr.core.store import Store
from mailmgr.features.viewer.service import Viewer

CSP = (
    "default-src 'none'; img-src 'self' data:{external}; style-src 'unsafe-inline'; "
    "font-src 'self' data:; frame-ancestors 'self'"
)
HEADERS = {"X-Content-Type-Options": "nosniff", "Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
ViewerFactory = Callable[[Store], tuple[Viewer, Callable[[int, int], dict[str, Any]], Callable[[], None]]]


def make_router(get_store: Callable[[], Store], factory: ViewerFactory) -> APIRouter:
    router = APIRouter(prefix="/api/mails")

    @contextmanager
    def session() -> Iterator[tuple[Viewer, Callable[[int, int], dict[str, Any]]]]:
        viewer, chunk, close = factory(get_store())
        try:
            yield viewer, chunk
        finally:
            close()

    def mail(viewer: Viewer, mid: int) -> MailView:
        try:
            value = viewer.reader.read(mid)
        except (OSError, ValueError, IndexError):
            raise HTTPException(404, "메일 원본을 읽을 수 없습니다") from None
        if value is None:
            raise HTTPException(404, "메일을 찾을 수 없습니다")
        return value

    def attachment(viewer: Viewer, mid: int, aid: int) -> MailView:
        try:
            value = viewer.reader.attached(mid, aid)
        except (OSError, ValueError, IndexError):
            raise HTTPException(404, "첨부 메일을 읽을 수 없습니다") from None
        if value is None:
            raise HTTPException(404, "첨부 메일을 찾을 수 없습니다")
        return value

    def body_response(
        viewer: Viewer, value: MailView, external: int, base: str | None = None
    ) -> HTMLResponse:
        return HTMLResponse(
            viewer.body(value, base).html,
            headers={
                **HEADERS,
                "Content-Security-Policy": CSP.format(external=" https:" if external == 1 else ""),
            },
        )

    def file_response(value: MailFile | None, *, image: bool = False) -> Response:
        if value is None or (image and not value.mime.startswith("image/")):
            raise HTTPException(404, "파일을 찾을 수 없습니다")
        inline = value.mime.startswith("image/") or value.mime == "application/pdf"
        name = value.filename.replace("\\", "/").rsplit("/", 1)[-1]
        headers = {
            **HEADERS,
            "Content-Disposition": (
                f"{'inline' if inline else 'attachment'}; filename*=UTF-8''{quote(name, safe='')}"
            ),
        }
        # PDF는 MIME·inline으로 내장 뷰어에 넘긴다. 본문 격리용 CSP를 여기에 적용하지 않는다.
        if value.mime != "application/pdf":
            headers["Content-Security-Policy"] = "default-src 'none'" + (
                "; sandbox" if value.mime == "image/svg+xml" or not inline else ""
            )
        return Response(
            value.data,
            media_type=value.mime,
            headers=headers,
        )

    @router.get("/{mid}")
    async def metadata(mid: int) -> dict[str, Any]:
        with session() as (viewer, _):
            return viewer.metadata(mail(viewer, mid))

    @router.get("/{mid}/body")
    async def body(mid: int, external: int = Query(0, ge=0, le=1)) -> HTMLResponse:
        with session() as (viewer, _):
            return body_response(viewer, mail(viewer, mid), external)

    @router.get("/{mid}/evidence")
    async def evidence(mid: int, chunk: int = Query(gt=0)) -> dict[str, Any]:
        with session() as (viewer, lookup):
            mail(viewer, mid)
            try:
                return lookup(mid, chunk)
            except KeyError:
                raise HTTPException(404, "이 메일의 근거 조각을 찾을 수 없습니다") from None
            except (ValueError, RuntimeError, OSError):
                raise HTTPException(409, "근거 조각을 다시 색인한 뒤 열어 주세요") from None

    @router.get("/{mid}/images/{digest}")
    async def image(mid: int, digest: str) -> Response:
        if not re.fullmatch(r"[a-f0-9]{64}", digest):
            raise HTTPException(404, "이미지를 찾을 수 없습니다")
        with session() as (viewer, _):
            return file_response(viewer.reader.file(mid, digest), image=True)

    @router.get("/{mid}/attachments/{aid}")
    async def download(mid: int, aid: int) -> Response:
        with session() as (viewer, _):
            value = mail(viewer, mid)
            att = next((a for a in value.attachments if a.id == aid), None)
            return file_response(viewer.reader.file(mid, att.blob_hash) if att and att.blob_hash else None)

    @router.get("/{mid}/attachments/{aid}/mail")
    async def attached(mid: int, aid: int) -> dict[str, Any]:
        with session() as (viewer, _):
            return viewer.metadata(attachment(viewer, mid, aid), f"/api/mails/{mid}/attachments/{aid}/mail")

    @router.get("/{mid}/attachments/{aid}/mail/body")
    async def attached_body(mid: int, aid: int, external: int = Query(0, ge=0, le=1)) -> HTMLResponse:
        with session() as (viewer, _):
            return body_response(
                viewer, attachment(viewer, mid, aid), external, f"/api/mails/{mid}/attachments/{aid}/mail"
            )

    @router.get("/{mid}/attachments/{aid}/mail/images/{digest}")
    async def attached_image(mid: int, aid: int, digest: str) -> Response:
        if not re.fullmatch(r"[a-f0-9]{64}", digest):
            raise HTTPException(404, "이미지를 찾을 수 없습니다")
        with session() as (viewer, _):
            return file_response(viewer.reader.file(mid, digest, attachment_id=aid), image=True)

    @router.get("/{mid}/attachments/{aid}/mail/attachments/{item_id}")
    async def attached_download(mid: int, aid: int, item_id: int) -> Response:
        with session() as (viewer, _):
            value = attachment(viewer, mid, aid)
            item = next((a for a in value.attachments if a.id == item_id), None)
            return file_response(
                viewer.reader.file(mid, item.blob_hash, attachment_id=aid)
                if item and item.blob_hash
                else None
            )

    @router.get("/{mid}/interpretation")
    async def interpretation(mid: int) -> PlainTextResponse:
        with session() as (viewer, _):
            path = viewer.document(mail(viewer, mid))
            if path is None:
                raise HTTPException(404, "메일 해석 문서가 없습니다")
            return PlainTextResponse(path.read_text(encoding="utf-8"), headers=HEADERS)

    @router.get("/{mid}/attachments/{aid}/text")
    async def attachment_text(mid: int, aid: int) -> PlainTextResponse:
        with session() as (viewer, _):
            value = mail(viewer, mid)
            listed = [a for a in value.attachments if not a.inline]
            ordinal = next((n for n, a in enumerate(listed, 1) if a.id == aid), None)
            path = viewer.document(value, ordinal) if ordinal is not None else None
            if path is None:
                raise HTTPException(404, "첨부 텍스트 문서가 없습니다")
            return PlainTextResponse(path.read_text(encoding="utf-8"), headers=HEADERS)

    return router
