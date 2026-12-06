"""단계 설정 API. 프롬프트 변경과 이력을 같은 트랜잭션으로 저장한다."""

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
from mailmgr.core.llm.config import list_stages, stage_default
from mailmgr.core.llm.prompts import history as prompt_history
from mailmgr.core.llm.prompts import prompt_version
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
    tool_mode: Literal["native", "json"] = "native"
    # 생각할 때의 토큰 한도(비우면 모델 기본값). 사내·외부 OpenAI 호환 연결에만 보낸다.
    thinking_budget: int | None = Field(default=None, ge=128, le=131072)
    # 생각(추론) 켜기·끄기. 비우면 모델·서버 기본값(네모트론은 켬, Ollama는 모델이 지원하면 켬).
    thinking: bool | None = Field(default=None, strict=True)


class ModelIn(BaseModel):
    endpoint: str = Field(min_length=1, max_length=64)
    model: str = Field(min_length=1, max_length=200)


def make_router(get_store: Callable[[], Store]) -> APIRouter:
    router = APIRouter(prefix="/api/llm")

    def read(stage: str) -> StageConfig:
        try:
            return load_stage(get_store().config, stage)
        except KeyError as exc:
            raise HTTPException(404, "단계를 찾을 수 없습니다") from exc

    def describe(st: StageConfig) -> dict[str, Any]:
        default = default_stages().get(st.stage)
        return dict(
            asdict(st),
            group="agent"
            if st.stage
            in {
                "qa_main",
                "qa_semantic_search",
                "qa_explore",
                "qa_verify",
                "qa_inquiry",
                "qa_compact",
                "qa_coverage",
                "qa_route",
                "thread_card_issues",
            }
            else "general",
            prompt_path=str(get_store().config.path(f"prompts/{st.stage}.md")),
            is_default=bool(
                default and st.prompt_version == prompt_version(default.system_prompt, default.retry_prompt)
            ),
        )

    def change(stage: str, changes: dict[str, Any]) -> dict[str, Any]:
        before = read(stage)
        if any(changes.get(key, "") is None for key in ("endpoint", "model", "max_tokens", "num_ctx")):
            raise HTTPException(400, "연결·모델·토큰 값을 입력하세요")
        if changes.get("endpoint", before.endpoint) != before.endpoint:
            # 연결만 바꾸면(질문 탭 모델 고르기) 직접 고치지 않은 토큰·생각 값은 새 연결의 기본값을 따른다.
            # 저장은 단계 행 전체를 쓰므로 여기서 바꾸지 않으면 옛 연결의 기본값이 굳는다.
            config = get_store().config
            old = stage_default(config, stage, before.endpoint)
            new = stage_default(config, stage, changes["endpoint"])
            for key in ("max_tokens", "num_ctx", "thinking"):
                if old and new and key not in changes and getattr(before, key) == getattr(old, key):
                    changes[key] = getattr(new, key)
        after = replace(before, **changes)
        if not after.model.strip() or not after.endpoint.strip():
            raise HTTPException(400, "연결과 모델을 입력하세요")
        if after.max_tokens >= after.num_ctx:
            raise HTTPException(400, "출력 최대 토큰은 문맥 길이보다 작아야 합니다")
        try:
            load_endpoint(get_store().config, after.endpoint)
        except KeyError as exc:
            raise HTTPException(400, "등록된 연결을 선택하세요") from exc
        save_stage(get_store().config, after)
        sync_stage_models(get_store().config, now_utc())
        return describe(read(stage))

    @router.get("/stages")
    def listing() -> dict[str, Any]:
        return {"items": [describe(st) for st in list_stages(get_store().config)]}

    @router.get("/stages/{stage}")
    def single(stage: str) -> dict[str, Any]:
        # 질문 탭 모델 단추처럼 단계 하나만 필요한 화면이 전체 목록을 읽지 않게 한다.
        return describe(read(stage))

    @router.put("/stages/{stage}")
    def update(stage: str, body: StageIn) -> dict[str, Any]:
        return change(stage, body.model_dump(exclude_unset=True))

    @router.post("/stages/{stage}/reset")
    def reset(stage: str) -> dict[str, Any]:
        default = default_stages().get(stage)
        if default is None:
            read(stage)
            raise HTTPException(400, "기본 프롬프트가 없는 단계입니다")
        return change(stage, dict(system_prompt=default.system_prompt, retry_prompt=default.retry_prompt))

    @router.get("/stages/{stage}/history")
    def history(stage: str) -> dict[str, Any]:
        read(stage)
        return {"items": prompt_history(get_store().config, stage)}

    @router.get("/models")
    def models() -> dict[str, Any]:
        return {"items": [asdict(m) for m in list_models(get_store().config)]}

    @router.post("/models")
    def model_add(body: ModelIn) -> dict[str, Any]:
        model = body.model.strip()
        if not model:
            raise HTTPException(400, "모델 이름을 입력하세요")
        # 기본 모델도 실제 목록에 먼저 넣어 ID가 가상 기본값과 충돌하지 않게 한다.
        sync_stage_models(get_store().config, now_utc())
        try:
            ident = add_model(get_store().config, body.endpoint, model, now_utc())
        except KeyError as exc:
            raise HTTPException(400, "등록된 연결을 선택하세요") from exc
        return dict(id=ident, endpoint=body.endpoint, model=model)

    @router.delete("/models/{model_id}")
    def model_delete(model_id: int) -> dict[str, str]:
        try:
            used_by = delete_model(get_store().config, model_id)
        except KeyError as exc:
            raise HTTPException(404, "모델 목록에 없는 항목입니다") from exc
        if used_by:
            names = ", ".join(STAGE_LABELS.get(s, s) for s in used_by)
            raise HTTPException(409, f"이 모델을 쓰는 단계가 있어 지울 수 없습니다: {names}")
        return {"status": "ok"}

    return router
