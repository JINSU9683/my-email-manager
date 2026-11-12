"""단계 설정 API. 프롬프트 변경과 이력을 같은 트랜잭션으로 저장한다."""

import json
from collections.abc import Callable
from dataclasses import asdict, replace
from typing import Any, Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from mailmgr.app.build.api import STAGE_LABELS
from mailmgr.app.llm_defaults import default_stages
from mailmgr.core.llm import (
    StageConfig,
    add_model,
    delete_model,
    list_models,
    load_endpoint,
    load_stage,
    save_stage,
    sync_stage_models,
)
from mailmgr.core.llm.config import DataClass
from mailmgr.core.store import Store, now_utc


class StageIn(BaseModel):
    endpoint: str | None = Field(default=None, min_length=1, max_length=64)
    model: str | None = Field(default=None, min_length=1, max_length=200)
    effort: Literal["low", "medium", "high", "xhigh", "max"] | None = None
    system_prompt: str | None = Field(default=None, max_length=50000)
    retry_prompt: str | None = Field(default=None, max_length=50000)
    # 토큰 값: 출력 최대 토큰과 문맥 길이(입력+출력 한도, 모델이 받는 최대 길이에 맞춘다).
    max_tokens: int | None = Field(default=None, ge=16, le=262144)
    num_ctx: int | None = Field(default=None, ge=512, le=2_000_000)


class ModelIn(BaseModel):
    endpoint: str = Field(min_length=1, max_length=64)
    model: str = Field(min_length=1, max_length=200)


def make_router(get_store: Callable[[], Store]) -> APIRouter:
    router = APIRouter(prefix="/api/llm")

    def read(stage: str) -> StageConfig:
        try:
            return load_stage(get_store().writer, stage)
        except KeyError as exc:
            raise HTTPException(404, "단계를 찾을 수 없습니다") from exc

    def change(stage: str, changes: dict[str, Any], action: str) -> dict[str, Any]:
        # 단계 설정은 LLM을 부를 때마다 다시 읽으므로 적재 중에도 저장하고 다음 호출부터 쓴다.
        # 결과마다 모델·프롬프트 버전이 ai_run에 남아 바뀌기 전 결과와 구분된다.
        store = get_store()
        before = read(stage)
        if any(changes.get(key, "") is None for key in ("endpoint", "model", "max_tokens", "num_ctx")):
            raise HTTPException(400, "연결·모델·토큰 값을 입력하세요")
        after = replace(before, **changes)
        if not after.model.strip() or not after.endpoint.strip():
            raise HTTPException(400, "연결과 모델을 입력하세요")
        if after.max_tokens >= after.num_ctx:
            raise HTTPException(400, "출력 최대 토큰은 문맥 길이보다 작아야 합니다")
        try:
            load_endpoint(store.writer, after.endpoint)
        except KeyError as exc:
            raise HTTPException(400, "등록된 연결을 선택하세요") from exc
        if after == before:
            return asdict(after)
        if (after.system_prompt, after.retry_prompt) != (before.system_prompt, before.retry_prompt):
            # API가 만든 버전은 숫자이며 기존 임의 버전도 충돌 없이 이어 간다.
            version = int(before.prompt_version) + 1 if before.prompt_version.isdecimal() else 2
            after = replace(after, prompt_version=str(version))
        with store.batch() as conn:
            save_stage(conn, after)
            sync_stage_models(conn, now_utc())
            conn.execute(
                "INSERT INTO llm_stage_history(stage,action,before_config,after_config,created_at)"
                " VALUES (?,?,?,?,?)",
                (
                    stage,
                    action,
                    json.dumps(asdict(before), ensure_ascii=False),
                    json.dumps(asdict(after), ensure_ascii=False),
                    now_utc(),
                ),
            )
        return asdict(after)

    @router.get("/stages")
    async def listing() -> dict[str, Any]:
        return {
            "items": [
                asdict(read(row[0]))
                for row in get_store().writer.execute("SELECT stage FROM llm_stage ORDER BY stage")
            ]
        }

    @router.put("/stages/{stage}")
    async def update(stage: str, body: StageIn) -> dict[str, Any]:
        return change(stage, body.model_dump(exclude_unset=True), "update")

    @router.post("/stages/{stage}/reset")
    async def reset(stage: str) -> dict[str, Any]:
        default = default_stages().get(stage)
        if default is None:
            read(stage)
            raise HTTPException(400, "기본 프롬프트가 없는 단계입니다")
        return change(
            stage, {"system_prompt": default.system_prompt, "retry_prompt": default.retry_prompt}, "reset"
        )

    @router.get("/stages/{stage}/history")
    async def history(stage: str) -> dict[str, Any]:
        read(stage)
        return {
            "items": [
                {
                    "id": row["id"],
                    "created_at": row["created_at"],
                    "action": row["action"],
                    "before": json.loads(row["before_config"]),
                    "after": json.loads(row["after_config"]),
                }
                for row in get_store().writer.execute(
                    "SELECT * FROM llm_stage_history WHERE stage=? ORDER BY id DESC", (stage,)
                )
            ]
        }

    # 모델 목록은 단계 실행에 영향이 없어 적재 중에도 바꿀 수 있다(단계가 쓰는 항목은 지우지 않는다).
    @router.get("/models")
    async def models() -> dict[str, Any]:
        conn = get_store().writer
        company = {
            row["name"]: DataClass.COMPANY_MAIL.value in json.loads(row["allowed"])
            for row in conn.execute("SELECT name, allowed FROM llm_endpoint")
        }
        return {
            "items": [
                {
                    "id": m.id,
                    "endpoint": m.endpoint,
                    "model": m.model,
                    "used_by": list(m.used_by),
                    "company_mail": company.get(m.endpoint, False),
                }
                for m in list_models(conn)
            ]
        }

    @router.post("/models")
    async def model_add(body: ModelIn) -> dict[str, Any]:
        model = body.model.strip()
        if not model:
            raise HTTPException(400, "모델 이름을 입력하세요")
        with get_store().batch() as conn:
            try:
                model_id = add_model(conn, body.endpoint, model, now_utc())
            except KeyError as exc:
                raise HTTPException(400, "등록된 연결을 선택하세요") from exc
        return {"id": model_id, "endpoint": body.endpoint, "model": model}

    @router.delete("/models/{model_id}")
    async def model_delete(model_id: int) -> dict[str, str]:
        with get_store().batch() as conn:
            try:
                used_by = delete_model(conn, model_id)
            except KeyError as exc:
                raise HTTPException(404, "모델 목록에 없는 항목입니다") from exc
        if used_by:
            names = ", ".join(STAGE_LABELS.get(s, s) for s in used_by)
            raise HTTPException(409, f"이 모델을 쓰는 단계가 있어 지울 수 없습니다: {names}")
        return {"status": "ok"}

    return router
