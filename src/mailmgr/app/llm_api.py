"""단계 설정 API. 프롬프트 변경과 이력을 같은 트랜잭션으로 저장한다."""

import json
from collections.abc import Callable
from dataclasses import asdict, replace
from typing import Any, Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from mailmgr.app.build.api import require_idle
from mailmgr.app.llm_defaults import default_stages
from mailmgr.core.llm import StageConfig, load_endpoint, load_stage, save_stage
from mailmgr.core.store import Store, now_utc


class StageIn(BaseModel):
    endpoint: str | None = Field(default=None, min_length=1, max_length=64)
    model: str | None = Field(default=None, min_length=1, max_length=200)
    effort: Literal["low", "medium", "high", "xhigh", "max"] | None = None
    system_prompt: str | None = Field(default=None, max_length=50000)
    retry_prompt: str | None = Field(default=None, max_length=50000)


def make_router(get_store: Callable[[], Store]) -> APIRouter:
    router = APIRouter(prefix="/api/llm/stages")

    def read(stage: str) -> StageConfig:
        try:
            return load_stage(get_store().writer, stage)
        except KeyError as exc:
            raise HTTPException(404, "단계를 찾을 수 없습니다") from exc

    def change(stage: str, changes: dict[str, Any], action: str) -> dict[str, Any]:
        store = get_store()
        require_idle(store)
        before = read(stage)
        if any(changes.get(key, "") is None for key in ("endpoint", "model")):
            raise HTTPException(400, "연결과 모델을 입력하세요")
        after = replace(before, **changes)
        if not after.model.strip() or not after.endpoint.strip():
            raise HTTPException(400, "연결과 모델을 입력하세요")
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

    @router.get("")
    async def listing() -> dict[str, Any]:
        return {
            "items": [
                asdict(read(row[0]))
                for row in get_store().writer.execute("SELECT stage FROM llm_stage ORDER BY stage")
            ]
        }

    @router.put("/{stage}")
    async def update(stage: str, body: StageIn) -> dict[str, Any]:
        return change(stage, body.model_dump(exclude_unset=True), "update")

    @router.post("/{stage}/reset")
    async def reset(stage: str) -> dict[str, Any]:
        default = default_stages().get(stage)
        if default is None:
            read(stage)
            raise HTTPException(400, "기본 프롬프트가 없는 단계입니다")
        return change(
            stage, {"system_prompt": default.system_prompt, "retry_prompt": default.retry_prompt}, "reset"
        )

    @router.get("/{stage}/history")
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

    return router
