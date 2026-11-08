"""LLM 게이트웨이: 기능 모듈이 LLM을 부르는 유일한 창구.

- 기능 모듈은 `invoke(conn, stage, messages, data_class)`만 부른다. 단계 설정(endpoint, 모델, effort,
  시스템 프롬프트)은 게이트웨이가 찾는다.
- 요청의 데이터 등급이 endpoint의 허용 등급에 없으면 요청을 보내지 않고 차단 기록을 남긴다.
  차단 기록은 메일 내용 없이 단계·endpoint·등급·시각만 `logs/llm-blocked.jsonl`에 쓴다. 호출한 쪽의
  트랜잭션이 되돌려져도 기록이 남게 하려는 것이다.
- 성공한 호출은 같은 트랜잭션에 실행 기록(`ai_run`)을 남기고 그 번호를 돌려준다.
  AI층 결과는 이 번호를 저장한다.
- 연결은 LangChain `ChatOpenAI`(OpenAI 호환), `ChatAnthropic`(Claude 방식),
  `ChatCodexExec`(`codex exec`)로 한다.
"""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage

from mailmgr.core.llm.config import DataClass, Endpoint, EndpointKind, StageConfig, load_endpoint, load_stage
from mailmgr.core.llm.credentials import CredentialStore
from mailmgr.core.store.db import now_utc

ChatFactory = Callable[[Endpoint, StageConfig, str | None], BaseChatModel]

# 키가 필요 없는 로컬 서버(Ollama 등)에도 클라이언트 라이브러리는 키 문자열을 요구한다.
NO_KEY = "not-needed"


class LlmBlockedError(RuntimeError):
    """허용 데이터 등급 때문에 요청을 보내지 않았다."""


@dataclass(frozen=True)
class LlmResult:
    text: str
    ai_run_id: int
    model: str
    endpoint: str


def default_chat_factory(ep: Endpoint, st: StageConfig, api_key: str | None) -> BaseChatModel:
    if ep.kind == EndpointKind.OPENAI:
        from langchain_openai import ChatOpenAI

        kwargs: dict[str, Any] = {
            "model": st.model,
            "base_url": ep.base_url,
            "api_key": api_key or NO_KEY,
            "max_tokens": st.max_tokens,
            "timeout": 600,
            "max_retries": 2,
        }
        if st.effort:
            kwargs["reasoning_effort"] = st.effort
        return ChatOpenAI(**kwargs)
    if ep.kind == EndpointKind.CODEX_EXEC:
        from mailmgr.core.llm.codex import ChatCodexExec

        return ChatCodexExec(executable=ep.base_url, model=st.model, effort=st.effort)
    from langchain_anthropic import ChatAnthropic

    kwargs = {
        "model": st.model,
        "base_url": ep.base_url,
        "api_key": api_key or NO_KEY,
        "max_tokens": st.max_tokens,
        "timeout": 600,
        "max_retries": 2,
    }
    if st.effort:
        kwargs["reasoning_effort"] = st.effort  # 요청의 output_config.effort로 들어간다
    return ChatAnthropic(**kwargs)


class LlmGateway:
    def __init__(
        self,
        credentials: CredentialStore,
        log_dir: Path,
        chat_factory: ChatFactory = default_chat_factory,
    ) -> None:
        self.credentials = credentials
        self.blocked_log = log_dir / "llm-blocked.jsonl"
        self.chat_factory = chat_factory

    def invoke(
        self,
        conn: sqlite3.Connection,
        stage: str,
        messages: Sequence[BaseMessage],
        data_class: DataClass,
    ) -> LlmResult:
        st = load_stage(conn, stage)
        ep = load_endpoint(conn, st.endpoint)
        self._check_allowed(stage, ep, data_class)
        model = self._model(ep, st)
        full: list[BaseMessage] = [SystemMessage(st.system_prompt)] if st.system_prompt else []
        full.extend(messages)
        started = now_utc()
        reply = model.invoke(full)
        text = _text_of(reply)
        usage = getattr(reply, "usage_metadata", None) or {}
        cur = conn.execute(
            "INSERT INTO ai_run (stage, endpoint, model, prompt_version, params, started_at, finished_at,"
            " input_tokens, output_tokens) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                stage,
                ep.name,
                st.model,
                st.prompt_version,
                json.dumps({"effort": st.effort, "max_tokens": st.max_tokens}, sort_keys=True),
                started,
                now_utc(),
                usage.get("input_tokens"),
                usage.get("output_tokens"),
            ),
        )
        if cur.lastrowid is None:
            raise RuntimeError("실행 기록 번호를 받지 못했다")
        return LlmResult(text=text, ai_run_id=cur.lastrowid, model=st.model, endpoint=ep.name)

    def test_endpoint(self, ep: Endpoint, model: str, effort: str | None = None) -> tuple[bool, float, str]:
        """연결 시험: 메일 내용 없는 짧은 요청을 보내 (성공 여부, 걸린 초, 응답 또는 오류)를 돌려준다.

        추론 모델은 출력 토큰 일부를 생각에 쓰므로 한도를 넉넉히 둔다.
        """
        self._check_allowed("connection_test", ep, DataClass.PUBLIC)
        st = StageConfig(
            stage="connection_test", endpoint=ep.name, model=model, effort=effort, max_tokens=2048
        )
        started = time.perf_counter()
        try:
            reply = self._model(ep, st).invoke([HumanMessage("Reply with the single word: pong")])
        except Exception as exc:  # 연결 시험은 실패 원인을 화면에 보여 준다
            return False, round(time.perf_counter() - started, 2), f"{type(exc).__name__}: {exc}"
        return True, round(time.perf_counter() - started, 2), _text_of(reply)[:200]

    def _model(self, ep: Endpoint, st: StageConfig) -> BaseChatModel:
        api_key = self.credentials.get(ep.credential_name) if ep.credential_name else None
        return self.chat_factory(ep, st, api_key)

    def _check_allowed(self, stage: str, ep: Endpoint, data_class: DataClass) -> None:
        if data_class in ep.allowed:
            return
        self.blocked_log.parent.mkdir(parents=True, exist_ok=True)
        record = {"at": now_utc(), "stage": stage, "endpoint": ep.name, "data_class": str(data_class)}
        with self.blocked_log.open("a", encoding="utf-8") as fp:
            fp.write(json.dumps(record, ensure_ascii=False) + "\n")
        raise LlmBlockedError(f"{ep.name}은(는) {data_class} 데이터를 받을 수 없다(단계: {stage})")


def _text_of(reply: BaseMessage) -> str:
    if isinstance(reply, AIMessage):
        return reply.text
    return str(reply.content)
