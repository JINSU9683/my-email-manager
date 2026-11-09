"""검색·평가 API. 각 백그라운드 요청은 자기 SQLite 연결을 사용한다."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import closing
from typing import Any, Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from mailmgr.app.search_runtime import SearchRuntime
from mailmgr.core.store import Store
from mailmgr.features.search.evaluation import recent_results, run_evaluation


class SearchInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    question: str = Field(min_length=1, max_length=2000)
    filters: dict[str, Any] | None = None
    previous_rewrite: dict[str, Any] | None = None
    page: int = Field(default=1, ge=1, le=5)


class EvaluationInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["keyword", "vector", "hybrid"] = "hybrid"
    rewrite: bool = True
    rerank: bool = True


def make_router(get_store: Callable[[], Store], runtime: SearchRuntime) -> APIRouter:
    router = APIRouter(prefix="/api")

    @router.post("/search")
    async def search(body: SearchInput) -> dict[str, Any]:
        data_dir = get_store().data_dir

        def execute() -> dict[str, Any]:
            store = Store(data_dir)
            try:
                with closing(store.reader()) as conn:
                    conn.execute("BEGIN")
                    try:
                        return runtime.service(conn).search(
                            conn,
                            body.question,
                            filters=body.filters,
                            previous_rewrite=body.previous_rewrite,
                            page=body.page,
                        )
                    except ValueError as exc:
                        raise HTTPException(422, "검색 입력을 확인하세요") from exc
            finally:
                store.close()

        return await asyncio.to_thread(execute)

    @router.post("/search/evaluation/run")
    async def evaluate(body: EvaluationInput) -> dict[str, Any]:
        data_dir = get_store().data_dir

        def execute() -> dict[str, Any]:
            store = Store(data_dir)
            try:
                try:
                    return run_evaluation(
                        store.writer,
                        runtime.service(store.writer),
                        mode=body.mode,
                        rewrite=body.rewrite,
                        rerank=body.rerank,
                        settings={"configuration": runtime.configuration(store.writer)},
                    )
                except ValueError as exc:
                    raise HTTPException(422, "평가 세트와 검색 설정을 확인하세요") from exc
            finally:
                store.close()

        return await asyncio.to_thread(execute)

    @router.get("/search/evaluation/recent")
    async def recent() -> dict[str, Any]:
        return {"items": recent_results(get_store().writer)}

    return router
