"""인용 진단의 HTTP 경계.

목록·상세는 읽기 전용이다. 쓰기는 다시 파싱 요청(`POST /reparse`) 하나뿐이며, 빌드 큐에 작업을 넣기만 하고
실제 정규화는 적재 스레드가 한다(수집 설계 "인용 진단에서 다시 파싱").
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import closing
from typing import TYPE_CHECKING, Any, Literal

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel, Field

from mailmgr.app.build.api import write_via
from mailmgr.app.build.worker import BuildExistsError
from mailmgr.app.quote_reparse import NothingToReparseError, reparse_status, start_reparse
from mailmgr.core.store import Store
from mailmgr.features.ingestion.quote_failures import (
    quote_failure_details,
    quote_failures,
    restored_list,
)
from mailmgr.features.ingestion.restored import restored_details

if TYPE_CHECKING:
    from mailmgr.app.build.worker import BuildWorker

Missing = Literal["sender", "sent", "to"]


class ReparseIn(BaseModel):
    mail_ids: list[int] | None = Field(default=None, min_length=1, max_length=100_000)
    missing: Missing | None = None


def make_router(
    get_store: Callable[[], Store], get_worker: Callable[[], BuildWorker] | None = None
) -> APIRouter:
    router = APIRouter(prefix="/api/quote-failures")

    def read(response: Response, operation: Callable[[Any, Any], dict[str, Any]]) -> dict[str, Any]:
        response.headers["Cache-Control"] = "no-store"
        with closing(Store(get_store().data_dir)) as store, closing(store.reader()) as conn:
            return operation(conn, store.blobs)

    @router.get("")
    def listing(
        response: Response, missing: Missing | None = None, cursor: str | None = None
    ) -> dict[str, Any]:
        try:
            return read(response, lambda conn, _: quote_failures(conn, missing, cursor))
        except ValueError as error:
            raise HTTPException(422, str(error)) from error

    @router.get("/reparse")
    def reparse_progress(response: Response) -> dict[str, Any]:
        return read(response, lambda conn, _: {"build": reparse_status(conn)})

    @router.post("/reparse")
    async def reparse(body: ReparseIn) -> dict[str, Any]:
        if get_worker is None:
            raise HTTPException(503, "작업 실행기가 없어 다시 파싱할 수 없습니다")
        worker = get_worker()
        try:
            started = await write_via(worker, lambda store: start_reparse(store, body.mail_ids, body.missing))
        except BuildExistsError as error:
            raise HTTPException(409, "다시 파싱이 이미 대기 중이거나 진행 중입니다") from error
        except NothingToReparseError as error:
            raise HTTPException(409, str(error)) from error
        # 사용자가 직접 시작한 작업이다. 그 전의 화면 사용 기록으로 바로 멈추지 않는다.
        worker.user_started()
        return started

    @router.get("/restored")
    def restored(response: Response, cursor: str | None = None) -> dict[str, Any]:
        try:
            return read(response, lambda conn, _: restored_list(conn, cursor))
        except ValueError as error:
            raise HTTPException(422, str(error)) from error

    @router.get("/restored/{mail_id}")
    def restored_detail(response: Response, mail_id: int) -> dict[str, Any]:
        try:
            return read(response, lambda conn, blobs: restored_details(conn, blobs, mail_id))
        except ValueError as error:
            raise HTTPException(404, "복원 메일을 찾을 수 없습니다") from error

    @router.get("/{mail_id}/{seq}")
    def detail(response: Response, mail_id: int, seq: int) -> dict[str, Any]:
        try:
            return read(response, lambda conn, blobs: quote_failure_details(conn, blobs, mail_id, seq))
        except LookupError as error:
            raise HTTPException(404, "인용을 찾을 수 없습니다") from error

    return router
