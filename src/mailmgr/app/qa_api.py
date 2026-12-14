"""서버 소유 질문 러너와 보관된 질문 대화를 연결한다."""

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from contextlib import closing
from dataclasses import asdict
from threading import Lock
from time import monotonic
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Path, Query, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator
from starlette.background import BackgroundTask
from starlette.responses import StreamingResponse

from mailmgr.app.qa_read import QaReader
from mailmgr.core.config import ConfigBrokenError
from mailmgr.core.config.models import QaDocument
from mailmgr.core.llm.config import load_endpoint, load_stage
from mailmgr.core.store import Store
from mailmgr.features.qa import store as persistence
from mailmgr.features.qa import trace
from mailmgr.features.qa.runner import Busy, QaRunner
from mailmgr.features.qa.schema import CHAT_DB_FILE
from mailmgr.features.qa.settings import (
    AGENT_STAGES,
    Limits,
    load_limits,
    load_tool_choice,
    load_trace_enabled,
    save_agent_tools,
    save_limits,
    save_trace_enabled,
)
from mailmgr.features.qa.skills import load_skills
from mailmgr.features.qa.tool_catalog import catalog

Id = Annotated[int, Path(ge=1)]


class AskIn(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    conversation_id: int | None = Field(default=None, ge=1)
    question: str = Field(min_length=1, max_length=2000)

    @field_validator("question")
    @classmethod
    def nonempty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("질문을 입력하세요")
        return value


class TraceBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    enabled: bool


class TitleIn(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    title: str = Field(min_length=1, max_length=100)

    @field_validator("title", mode="before")
    @classmethod
    def trim(cls, value: Any) -> Any:
        return value.strip() if isinstance(value, str) else value


class CompactIn(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    instructions: str = Field(default="", max_length=500)


class AgentToolsIn(BaseModel):
    """설정 → 도구에서 바꾼 이름과 켜짐 여부."""

    model_config = ConfigDict(extra="forbid", strict=True)
    tools: dict[str, bool] = Field(default_factory=dict, max_length=200)
    skills: dict[str, bool] = Field(default_factory=dict, max_length=200)


class StagesIn(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    endpoint: str = Field(min_length=1, max_length=64)
    model: str = Field(min_length=1, max_length=200)

    @field_validator("endpoint", "model")
    @classmethod
    def nonempty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("연결과 모델을 입력하세요")
        return value.strip()


def _missing() -> HTTPException:
    return HTTPException(404, "질문 대화 또는 턴을 찾을 수 없습니다")


def _describe_turn(reader: QaReader, turn: dict[str, Any]) -> dict[str, Any]:
    citations = turn["citations"]
    mail_ids = list(
        dict.fromkeys(
            mid
            for citation in citations
            for mid in [citation["mail_id"], *citation["mail_ids"]]
            if mid is not None
        )
    )
    cards = {row.mail_id: dict(asdict(row), gone=False) for row in reader.rows(mail_ids)}

    def card(mid: int) -> dict[str, Any]:
        return cards.get(mid, {"mail_id": mid, "gone": True})

    result = []
    for citation in citations:
        query = citation["query"]
        result.append(
            dict(
                number=citation["number"],
                kind=citation["kind"],
                mail=card(citation["mail_id"]) if citation["mail_id"] is not None else None,
                excerpts=citation["excerpts"],
                query={**query, "mails": [card(mid) for mid in citation["mail_ids"]]}
                if query is not None
                else None,
            )
        )
    return {**turn, "citations": result}


def make_router(get_store: Callable[[], Store], get_runner: Callable[[], QaRunner]) -> APIRouter:
    router = APIRouter(prefix="/api/qa")
    connections, connection_lock = 0, Lock()

    def chat_store() -> Store:
        mail = get_store()
        return Store(mail.data_dir, db_file=CHAT_DB_FILE, config=mail.config)

    def read_turn(tid: int, after: int = 0) -> dict[str, Any]:
        turn = get_runner().status(tid, after)
        if turn is None:
            raise _missing()
        store = get_store()
        with closing(store.reader()) as conn:
            return _describe_turn(QaReader(conn, store.data_dir, store.config), turn)

    @router.get("/conversations")
    def conversations() -> dict[str, Any]:
        with closing(chat_store()) as chat, closing(chat.reader()) as conn:
            return {"items": persistence.list_conversations(conn)}

    @router.get("/conversations/{conversation_id}")
    def conversation(conversation_id: Id) -> dict[str, Any]:
        store = get_store()
        with closing(chat_store()) as chat, closing(chat.reader()) as conn:
            value = persistence.get_conversation(conn, conversation_id)
            if value is None:
                raise _missing()
        with closing(store.reader()) as mail:
            reader = QaReader(mail, store.data_dir, store.config)
            value["turns"] = [_describe_turn(reader, turn) for turn in value["turns"]]
        return value

    @router.patch("/conversations/{conversation_id}")
    def rename(conversation_id: Id, value: TitleIn) -> dict[str, str]:
        with closing(chat_store()) as chat, chat.batch() as conn:
            if not persistence.rename_conversation(conn, conversation_id, value.title):
                raise _missing()
        return {"status": "ok"}

    @router.get("/conversations/{conversation_id}/context")
    def conversation_context(conversation_id: Id) -> dict[str, Any]:
        try:
            return get_runner().context(conversation_id)
        except KeyError:
            raise _missing() from None

    @router.post("/conversations/{conversation_id}/compact", status_code=202)
    def compact_conversation(conversation_id: Id, value: CompactIn | None = None) -> dict[str, str]:
        try:
            get_runner().start_compaction(conversation_id, value.instructions if value else "")
        except Busy as exc:
            raise HTTPException(409, str(exc)) from None
        except KeyError:
            raise _missing() from None
        except ValueError as exc:
            if str(exc) != "too_small":
                raise
            raise HTTPException(400, "too_small") from None
        return {"events": f"/api/qa/conversations/{conversation_id}/compact/events"}

    @router.delete("/conversations/{conversation_id}")
    def delete(conversation_id: Id) -> dict[str, str]:
        runner, store = get_runner(), get_store()
        # 시작·재시도와 중지→삭제가 겹치지 않게 한다.
        with runner.lock, closing(chat_store()) as chat:
            with closing(chat.reader()) as conn:
                value = persistence.get_conversation(conn, conversation_id)
            if value is None:
                raise _missing()
            for turn in value["turns"]:
                if turn["status"] == "running":
                    runner.stop(turn["id"])
            runner.discard_compaction(conversation_id)
            with chat.batch() as conn:
                ids = persistence.delete_conversation(conn, conversation_id)
            trace.remove(store.data_dir, ids)
        return {"status": "ok"}

    @router.post("/ask")
    def ask(value: AskIn) -> dict[str, int]:
        try:
            cid, tid = get_runner().start(value.conversation_id, value.question)
        except Busy as exc:
            raise HTTPException(409, "질문 또는 답변 평가가 실행 중입니다") from exc
        except KeyError as exc:
            raise _missing() from exc
        return {"conversation_id": cid, "turn_id": tid}

    @router.get("/turns/{turn_id}")
    def turn(turn_id: Id, after: Annotated[int, Query(ge=0)] = 0) -> dict[str, Any]:
        result = read_turn(turn_id, after)
        result["events"] = [e for e in result["events"] if e["seq"] > after]
        return result

    @router.get("/turns/{turn_id}/events")
    def events(
        turn_id: Id, request: Request, after: Annotated[int | None, Query(ge=0)] = None
    ) -> StreamingResponse:
        runner = get_runner()
        return event_stream(lambda cursor: runner.status(turn_id, cursor), request, after)

    @router.get("/conversations/{conversation_id}/compact/events")
    def compaction_events(
        conversation_id: Id, request: Request, after: Annotated[int | None, Query(ge=0)] = None
    ) -> StreamingResponse:
        runner = get_runner()
        return event_stream(lambda cursor: runner.compaction_status(conversation_id, cursor), request, after)

    @router.post("/conversations/{conversation_id}/compact/stop")
    def stop_compaction(conversation_id: Id) -> dict[str, bool]:
        runner = get_runner()
        if runner.compaction_status(conversation_id) is None:
            raise _missing()
        return {"stopped": runner.stop_compaction(conversation_id)}

    def event_stream(
        status: Callable[[int], dict[str, Any] | None], request: Request, after: int | None
    ) -> StreamingResponse:
        """status는 커서를 받아 그 뒤 사건을 준다(합친 조각은 커서 뒤 글만, 2026-12-14)."""
        nonlocal connections
        if after is None:
            try:
                after = max(0, int(request.headers.get("Last-Event-ID", "0")))
            except ValueError:
                raise HTTPException(
                    422,
                    [{"loc": ["header", "Last-Event-ID"], "msg": "invalid_sequence", "type": "value_error"}],
                ) from None
        if status(after) is None:
            raise _missing()
        with connection_lock:
            if connections >= 4:
                raise HTTPException(429, "event_connections_limit")
            connections += 1

        released = False

        def release() -> None:
            nonlocal connections, released
            with connection_lock:
                if not released:
                    connections -= 1
                    released = True

        async def stream() -> AsyncIterator[str]:
            cursor, heartbeat = after, monotonic()
            try:
                while not await request.is_disconnected():
                    # 스트림 본문은 이벤트 루프에서 돈다. 상태 읽기는 DB를 열고 실행기 잠금을 기다린다.
                    turn = await asyncio.to_thread(status, cursor)
                    if turn is None:
                        return
                    for value in turn["events"]:
                        if value["seq"] <= cursor:
                            continue
                        cursor = value["seq"]
                        data = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
                        yield f"id: {cursor}\ndata: {data}\n\n"
                        if value["type"] == "end":
                            return
                    if turn["status"] != "running":
                        return
                    if monotonic() - heartbeat >= 15:
                        yield ": keep-alive\n\n"
                        heartbeat = monotonic()
                    await asyncio.sleep(0.1)
            finally:
                release()

        return StreamingResponse(
            stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            background=BackgroundTask(release),
        )

    @router.post("/turns/{turn_id}/stop")
    def stop(turn_id: Id) -> dict[str, Any]:
        if get_runner().status(turn_id) is None:
            raise _missing()
        get_runner().stop(turn_id)
        return read_turn(turn_id)

    @router.post("/turns/{turn_id}/retry")
    def retry(turn_id: Id) -> dict[str, int]:
        runner = get_runner()
        if runner.status(turn_id) is None:
            raise _missing()
        try:
            cid, tid = runner.retry(turn_id)
        except Busy as exc:
            raise HTTPException(409, "질문 또는 답변 평가가 실행 중입니다") from exc
        except ValueError as exc:
            raise HTTPException(409, "실패하거나 중지된 마지막 턴만 다시 시도할 수 있습니다") from exc
        except KeyError as exc:
            raise _missing() from exc
        return {"conversation_id": cid, "turn_id": tid}

    def _trace_turn(turn_id: int) -> Any:
        store = get_store()
        with closing(chat_store()) as chat, closing(chat.reader()) as conn:
            if persistence.get_turn(conn, turn_id) is None:
                raise _missing()
        return store

    # 파일을 읽으므로 def 경로다(응답성 지침). 큰 칸은 줄 단위로 줄여 읽는다.
    @router.get("/turns/{turn_id}/trace")
    def turn_trace(turn_id: Id) -> dict[str, Any]:
        store = _trace_turn(turn_id)
        found = trace.read_index(store.data_dir, turn_id)
        if found is None:
            raise HTTPException(404, "trace_missing")
        return found

    @router.get("/turns/{turn_id}/trace/span")
    def turn_trace_span(turn_id: Id, id: str = Query(min_length=1, max_length=300)) -> dict[str, Any]:
        store = _trace_turn(turn_id)
        found = trace.read_span(store.data_dir, turn_id, id)
        if found is None:
            raise HTTPException(404, "trace_missing")
        if not found["records"]:
            raise HTTPException(404, "span_missing")
        return found

    def _trace_status() -> dict[str, Any]:
        store = get_store()
        return trace.status(store.data_dir, load_trace_enabled(store.config))

    @router.get("/settings")
    def settings() -> dict[str, Any]:
        store = get_store()
        return dict(
            limits=asdict(load_limits(store.config)),
            trace=_trace_status(),
            running_turn_id=get_runner().running_turn_id,
        )

    @router.put("/settings/trace")
    def trace_settings(value: TraceBody) -> dict[str, Any]:
        save_trace_enabled(get_store().config, value.enabled)
        return _trace_status()

    @router.put("/settings/limits")
    def limits(value: QaDocument) -> dict[str, Any]:
        save_limits(
            get_store().config,
            Limits(**value.model_dump(exclude={"agents", "trace"})),
            preserve_mode="evidence_mode" not in value.model_fields_set,
            preserve_parallel="parallel_subagents" not in value.model_fields_set,
            preserve_auto_compact="auto_compact" not in value.model_fields_set,
            preserve_auto_compact_pct="auto_compact_pct" not in value.model_fields_set,
            preserve_max_concurrent="max_concurrent" not in value.model_fields_set,
        )
        get_runner().dispatch_waiting()
        return settings()

    @router.get("/tools")
    def tools() -> dict[str, Any]:
        config = get_store().config
        skills = load_skills(config)
        return {
            "agents": catalog(skills, load_tool_choice(config, skills), load_limits(config).evidence_mode)
        }

    @router.put("/tools/{stage}")
    def save_tools(stage: str, value: AgentToolsIn) -> dict[str, Any]:
        config = get_store().config
        try:
            save_agent_tools(config, stage, value.tools, value.skills)
        except KeyError as exc:
            raise HTTPException(404, "없는 에이전트입니다") from exc
        except ConfigBrokenError as exc:
            raise HTTPException(422, f"{exc}. 설정 파일을 고친 뒤 다시 시도하세요.") from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return tools()

    @router.put("/settings/stages")
    def stages(value: StagesIn) -> dict[str, Any]:
        config = get_store().config
        try:
            load_endpoint(config, value.endpoint)
        except KeyError as exc:
            raise HTTPException(
                422, [{"loc": ["body", "endpoint"], "msg": "등록된 연결을 선택하세요", "type": "value_error"}]
            ) from exc

        def update(doc: dict[str, Any]) -> None:
            rows = doc.setdefault("llm", {}).setdefault("stages", {})
            for name in AGENT_STAGES:
                rows.setdefault(name, {}).update(endpoint=value.endpoint, model=value.model)

        # 한 번의 원자적 설정 저장으로 일곱 단계만 바꾼다. 프롬프트·한도는 보존한다.
        config.update_yaml("settings.yaml", update)
        get_runner().dispatch_waiting()
        return {"items": [asdict(load_stage(config, name)) for name in AGENT_STAGES]}

    return router
