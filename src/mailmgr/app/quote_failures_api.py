"""인용 진단의 읽기 전용 HTTP 경계."""

from collections.abc import Callable
from contextlib import closing
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Response

from mailmgr.core.store import Store
from mailmgr.features.ingestion.quote_failures import (
    quote_failure_details,
    quote_failures,
    restored_list,
)
from mailmgr.features.ingestion.restored import restored_details


def make_router(get_store: Callable[[], Store]) -> APIRouter:
    router = APIRouter(prefix="/api/quote-failures")

    def read(response: Response, operation: Callable[[Any, Any], dict[str, Any]]) -> dict[str, Any]:
        response.headers["Cache-Control"] = "no-store"
        with closing(Store(get_store().data_dir)) as store, closing(store.reader()) as conn:
            return operation(conn, store.blobs)

    @router.get("")
    def listing(
        response: Response, missing: Literal["sender", "sent", "to"] | None = None, cursor: str | None = None
    ) -> dict[str, Any]:
        try:
            return read(response, lambda conn, _: quote_failures(conn, missing, cursor))
        except ValueError as error:
            raise HTTPException(422, str(error)) from error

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
