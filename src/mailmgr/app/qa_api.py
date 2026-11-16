"""서버 소유 질문 러너와 보관된 질문 대화를 연결한다."""

import sqlite3
from collections.abc import Callable
from contextlib import closing
from dataclasses import asdict
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Path
from pydantic import BaseModel, ConfigDict, Field, field_validator

from mailmgr.app.qa_read import QaReader
from mailmgr.core.config.models import QaDocument
from mailmgr.core.llm.config import load_endpoint, load_stage
from mailmgr.core.store import Store
from mailmgr.features.qa import store as persistence
from mailmgr.features.qa import trace
from mailmgr.features.qa.runner import Busy, QaRunner
from mailmgr.features.qa.settings import Limits, load_limits, save_limits

AGENT_STAGES = (
    "qa_main",
    "qa_evidence",
    "qa_reader",
    "qa_verify",
    "qa_inquiry",
    "qa_compact",
    "qa_coverage",
)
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


def _describe_turn(store: Store, conn: sqlite3.Connection, turn: dict[str, Any]) -> dict[str, Any]:
    reader = QaReader(conn, store.data_dir, store.config)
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

    def read_turn(tid: int) -> dict[str, Any]:
        turn = get_runner().status(tid)
        if turn is None:
            raise _missing()
        store = get_store()
        with closing(store.reader()) as conn:
            return _describe_turn(store, conn, turn)

    @router.get("/conversations")
    def conversations() -> dict[str, Any]:
        with closing(get_store().reader()) as conn:
            return {"items": persistence.list_conversations(conn)}

    @router.get("/conversations/{conversation_id}")
    def conversation(conversation_id: Id) -> dict[str, Any]:
        store = get_store()
        with closing(store.reader()) as conn:
            value = persistence.get_conversation(conn, conversation_id)
            if value is None:
                raise _missing()
            value["turns"] = [_describe_turn(store, conn, turn) for turn in value["turns"]]
        return value

    @router.delete("/conversations/{conversation_id}")
    def delete(conversation_id: Id) -> dict[str, str]:
        runner, store = get_runner(), get_store()
        # 시작·재시도와 중지→삭제가 겹치지 않게 한다.
        with runner.lock:
            with closing(store.reader()) as conn:
                value = persistence.get_conversation(conn, conversation_id)
            if value is None:
                raise _missing()
            for turn in value["turns"]:
                if turn["status"] == "running":
                    runner.stop(turn["id"])
            # 제어 Store의 쓰기 연결은 루프 소유이므로 이 요청 스레드의 연결을 연다.
            own = Store(store.data_dir, config=store.config)
            try:
                with own.batch() as conn:
                    ids = persistence.delete_conversation(conn, conversation_id)
            finally:
                own.close()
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
    def turn(turn_id: Id) -> dict[str, Any]:
        return read_turn(turn_id)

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

    @router.get("/turns/{turn_id}/trace")
    def turn_trace(turn_id: Id) -> dict[str, Any]:
        store = get_store()
        with closing(store.reader()) as conn:
            if persistence.get_turn(conn, turn_id) is None:
                raise _missing()
        lines = trace.read(store.data_dir, turn_id)
        if not lines:
            raise HTTPException(404, "상세 기록이 없습니다")
        return {"lines": lines}

    @router.get("/settings")
    def settings() -> dict[str, Any]:
        store = get_store()
        return dict(
            limits=asdict(load_limits(store.config)),
            trace=dict(enabled=trace.enabled(), directory=str(trace.directory(store.data_dir))),
            running_turn_id=get_runner().running_turn_id,
        )

    @router.put("/settings/limits")
    def limits(value: QaDocument) -> dict[str, Any]:
        save_limits(get_store().config, Limits(value.max_calls, value.time_limit_s))
        return settings()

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
        return {"items": [asdict(load_stage(config, name)) for name in AGENT_STAGES]}

    return router
