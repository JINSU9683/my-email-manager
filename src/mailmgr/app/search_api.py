"""검색·평가 API. 각 백그라운드 요청은 자기 SQLite 연결을 사용한다."""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import Callable
from contextlib import closing
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from mailmgr.app.assembly import open_eval_store
from mailmgr.app.search_runtime import RERANKER_CHOICES, RERANKER_SETTING, SearchRuntime
from mailmgr.core.llm import LlmGateway, WindowsCredentialStore
from mailmgr.core.store import Store
from mailmgr.features.search.evaluation import (
    LLM_FAILED,
    CandidateError,
    delete_question,
    generate_candidates,
    list_questions,
    recent_results,
    run_evaluation,
    save_question,
)


class SearchInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    question: str = Field(min_length=1, max_length=2000)
    filters: dict[str, Any] | None = None
    previous_rewrite: dict[str, Any] | None = None
    page: int = Field(default=1, ge=1, le=5)
    attachments: bool = True


class EvaluationInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["keyword", "vector", "hybrid"] = "hybrid"
    rewrite: bool = True
    rerank: bool = True
    source: Literal["sample", "user"] | None = None


class SearchSettingsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reranker: str | None = None


class CandidateInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    count: int = Field(default=20, ge=1, le=20)


class QuestionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    question: str = Field(min_length=1, max_length=2000)
    answer_mail_ids: list[int] = Field(min_length=1, max_length=100)
    type: str = Field(default="body", min_length=1, max_length=50)
    enabled: bool = True


def make_router(get_store: Callable[[], Store], runtime: SearchRuntime) -> APIRouter:
    router = APIRouter(prefix="/api")

    def session_store() -> Store:
        # 연결은 각 동기 라우트의 스레드에서 열고 closing으로 같은 스레드에서 닫는다.
        return Store(get_store().data_dir, config=get_store().config)

    store_dependency = Depends(session_store)

    def eval_store() -> Store:
        store = get_store()
        return open_eval_store(store.data_dir, store.config.config_dir)

    @router.post("/search")
    async def search(body: SearchInput, request: Request) -> dict[str, Any]:
        return await execute_search(body, request, enrich=False)

    @router.post("/search/enrich")
    async def enrich(body: SearchInput, request: Request) -> dict[str, Any]:
        return await execute_search(body, request, enrich=True)

    async def execute_search(body: SearchInput, request: Request, *, enrich: bool) -> dict[str, Any]:
        data_dir = get_store().data_dir
        cancelled = threading.Event()

        def check_cancel() -> None:
            if cancelled.is_set():
                raise InterruptedError("검색 중지")

        async def disconnected() -> None:
            while not await request.is_disconnected():
                await asyncio.sleep(0.025)
            cancelled.set()

        def execute() -> dict[str, Any]:
            store = Store(data_dir, config=get_store().config)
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
                            attachments=body.attachments,
                            rewrite=enrich,
                            rerank=enrich,
                            check_cancel=check_cancel,
                        )
                    except InterruptedError as exc:
                        raise HTTPException(499, "검색을 중지했습니다") from exc
                    except ValueError as exc:
                        raise HTTPException(422, "검색 입력을 확인하세요") from exc
            finally:
                store.close()

        task = asyncio.create_task(asyncio.to_thread(execute))
        monitor = asyncio.create_task(disconnected())
        try:
            done, _ = await asyncio.wait((task, monitor), return_when=asyncio.FIRST_COMPLETED)
            if task in done:
                return task.result()
            raise HTTPException(499, "검색을 중지했습니다")
        finally:
            cancelled.set()
            monitor.cancel()
            task.cancel()
            await asyncio.gather(monitor, task, return_exceptions=True)

    @router.get("/search/settings")
    def search_settings(store: Store = store_dependency) -> dict[str, Any]:
        with closing(store):
            return {
                "reranker": runtime.reranker_choice(store.writer),
                "reranker_choices": list(RERANKER_CHOICES),
            }

    @router.post("/search/settings")
    def save_search_settings(body: SearchSettingsInput, store: Store = store_dependency) -> dict[str, Any]:
        if body.reranker is not None and body.reranker not in RERANKER_CHOICES:
            raise HTTPException(422, "리랭커를 확인하세요")
        with closing(store), store.batch() as conn:
            if body.reranker is None:
                conn.execute("DELETE FROM setting WHERE key=?", (RERANKER_SETTING,))
            else:
                conn.execute(
                    "INSERT INTO setting(key,value) VALUES(?,?)"
                    " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (RERANKER_SETTING, json.dumps(body.reranker)),
                )
        return {"reranker": body.reranker}

    @router.post("/search/evaluation/run")
    async def evaluate(body: EvaluationInput) -> dict[str, Any]:
        def execute() -> dict[str, Any]:
            with closing(session_store()) as store, closing(eval_store()) as evaluation:
                try:
                    return run_evaluation(
                        store.writer,
                        runtime.service(store.writer),
                        eval_conn=evaluation.writer,
                        mode=body.mode,
                        rewrite=body.rewrite,
                        rerank=body.rerank,
                        source=body.source,
                        settings={"configuration": runtime.configuration(store.writer)},
                    )
                except ValueError as exc:
                    raise HTTPException(422, "평가 세트와 검색 설정을 확인하세요") from exc

        return await asyncio.to_thread(execute)

    @router.get("/search/evaluation/recent")
    def recent() -> dict[str, Any]:
        with closing(eval_store()) as store:
            return {"items": recent_results(store.writer)}

    @router.post("/search/evaluation/candidates")
    async def candidates(body: CandidateInput) -> dict[str, Any]:
        data_dir = get_store().data_dir

        def execute() -> dict[str, Any]:
            store = Store(data_dir, config=get_store().config)
            try:
                gateway = LlmGateway(WindowsCredentialStore(), data_dir / "logs", config=store.config)
                return {"items": generate_candidates(store.writer, gateway, count=body.count)}
            except CandidateError as exc:
                raise HTTPException(422, str(exc)) from exc
            except Exception as exc:
                # 예외에 모델 응답이나 메일이 들어 있을 수 있어 응답·로그에 복제하지 않는다.
                raise HTTPException(422, LLM_FAILED) from exc
            finally:
                store.close()

        return await asyncio.to_thread(execute)

    @router.get("/search/evaluation/questions")
    def questions(source: Literal["sample", "user"] | None = None) -> dict[str, Any]:
        with closing(eval_store()) as store:
            return {"items": list_questions(store.writer, source)}

    def write_question(store: Store, body: QuestionInput, question_id: str | None = None) -> dict[str, Any]:
        try:
            with closing(store), closing(store.reader()) as mail, closing(eval_store()) as evaluation:
                saved_id = save_question(
                    evaluation.writer,
                    mail_conn=mail,
                    question=body.question,
                    answer_mail_ids=body.answer_mail_ids,
                    kind=body.type,
                    enabled=body.enabled,
                    question_id=question_id,
                )
            return {"id": saved_id}
        except KeyError as exc:
            raise HTTPException(404, "평가 문항을 찾지 못했습니다") from exc
        except ValueError as exc:
            raise HTTPException(422, "질문과 정답 메일 번호를 확인하세요") from exc

    @router.post("/search/evaluation/questions")
    def add_question(body: QuestionInput, store: Store = store_dependency) -> dict[str, Any]:
        return write_question(store, body)

    @router.post("/search/evaluation/questions/{question_id}")
    def update_question(
        question_id: str, body: QuestionInput, store: Store = store_dependency
    ) -> dict[str, Any]:
        return write_question(store, body, question_id)

    @router.post("/search/evaluation/questions/{question_id}/delete")
    def remove_question(question_id: str) -> dict[str, Any]:
        try:
            with closing(eval_store()) as evaluation:
                delete_question(evaluation.writer, question_id)
        except KeyError as exc:
            raise HTTPException(404, "평가 문항을 찾지 못했습니다") from exc
        return {"deleted": True}

    return router
