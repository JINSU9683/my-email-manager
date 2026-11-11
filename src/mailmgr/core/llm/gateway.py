"""LLM 게이트웨이: 기능 모듈이 LLM을 부르는 유일한 창구.

- 기능 모듈은 `invoke(conn, stage, messages, data_class)`만 부른다. 단계 설정(endpoint, 모델, effort,
  시스템 프롬프트)은 게이트웨이가 찾는다.
- 요청의 데이터 등급이 endpoint의 허용 등급에 없으면 요청을 보내지 않고 차단 기록을 남긴다.
  차단 기록은 메일 내용 없이 단계·endpoint·등급·시각만 `logs/llm-blocked.jsonl`에 쓴다. 호출한 쪽의
  트랜잭션이 되돌려져도 기록이 남게 하려는 것이다.
- 모든 시도는 같은 트랜잭션에 실행 기록(`ai_run`)을 남기고 마지막 번호를 돌려준다.
  AI층 결과는 이 번호를 저장한다.
- 연결은 LangChain `ChatOllama`(로컬 Ollama), `ChatOpenAI`(OpenAI 호환), `ChatAnthropic`(Claude 방식),
  `ChatCodexExec`(`codex exec`)로 한다.
"""

from __future__ import annotations

import json
import sqlite3
import time
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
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
    status: str = "done"
    attempts: int = 1


class InvalidResponse(ValueError):
    """단계별 형식 검증 실패. 거부는 끝까지 실패하면 refused로 남긴다."""

    def __init__(self, message: str, *, refused: bool = False) -> None:
        super().__init__(message)
        self.refused = refused


class LlmUnavailable(RuntimeError):
    """연결·서버 쪽 오류. 항목을 실패로 굳히지 않고 작업을 멈춰 나중에 다시 돌게 한다."""


_RETRY_LATER_CODES = frozenset({404, 408, 429})  # 모델 없음(설정)·시간 초과·과부하


def _unavailable(exc: Exception) -> bool:
    """메일 항목 탓이 아닌 오류인가. Ollama가 꺼져 있을 때 모든 항목이 failed로 굳으면 안 된다."""
    if isinstance(exc, (OSError, httpx.TransportError)):
        return True
    code = getattr(exc, "status_code", None)
    if isinstance(code, int) and (code >= 500 or code in _RETRY_LATER_CODES or code < 0):
        return True
    name = type(exc).__name__
    return "Connection" in name or "Timeout" in name


@lru_cache(maxsize=128)
def _ollama_supports_thinking(base_url: str, model: str) -> bool:
    """모델 기능은 프로세스 안에 캐시한다. 메일 내용 없는 로컬 메타데이터 요청이다."""
    parsed = urlparse(base_url)
    if parsed.hostname not in {"127.0.0.1", "localhost", "::1"} or parsed.scheme not in {"http", "https"}:
        return False
    request = urllib.request.Request(  # noqa: S310 - 위에서 로컬 HTTP(S)만 허용
        base_url.removesuffix("/v1").rstrip("/") + "/api/show",
        data=json.dumps({"model": model}).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=10) as response:  # noqa: S310 - 로컬 주소만
        return "thinking" in json.load(response).get("capabilities", [])


def default_chat_factory(ep: Endpoint, st: StageConfig, api_key: str | None) -> BaseChatModel:
    if ep.kind == EndpointKind.OPENAI:
        url = urlparse(ep.base_url)
        if ep.name == "ollama" and url.hostname in {"127.0.0.1", "localhost", "::1"}:
            from langchain_ollama import ChatOllama

            try:
                thinking = st.thinking
                if thinking is None:
                    thinking = _ollama_supports_thinking(ep.base_url, st.model)
            except (OSError, ValueError):
                # 일시적인 연결 실패는 캐시에 넣지 않는다. 실제 호출 실패는 ai_run에 남는다.
                thinking = False
            return ChatOllama(
                model=st.model,
                base_url=ep.base_url.removesuffix("/v1"),
                num_ctx=st.num_ctx,
                num_predict=st.max_tokens,
                reasoning=thinking if st.thinking is not None else (True if thinking else None),
                format=st.response_format or "",
                keep_alive=-1 if st.stage == "query_rewrite" else None,
                client_kwargs={"timeout": st.timeout},
            )
        from langchain_openai import ChatOpenAI

        kwargs: dict[str, Any] = {
            "model": st.model,
            "base_url": ep.base_url,
            "api_key": api_key or NO_KEY,
            "max_tokens": st.max_tokens,
            "timeout": st.timeout,
            "max_retries": st.retries,
        }
        if st.effort:
            kwargs["reasoning_effort"] = st.effort
        if st.response_format:
            kwargs["model_kwargs"] = {"response_format": {"type": "json_object"}}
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
        "timeout": st.timeout,
        "max_retries": st.retries,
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
        validate: Callable[[str], object] | None = None,
        retry_instruction: str | None = None,
    ) -> LlmResult:
        st = load_stage(conn, stage)
        retry_instruction = st.retry_prompt if st.retry_prompt is not None else retry_instruction
        ep = load_endpoint(conn, st.endpoint)
        self._check_allowed(stage, ep, data_class)
        model = self._model(ep, st)
        thinking = getattr(model, "reasoning", None)
        full: list[BaseMessage] = [SystemMessage(st.system_prompt)] if st.system_prompt else []
        full.extend(messages)
        attempts = st.retries + 1
        for attempt in range(1, attempts + 1):
            started, text, status, error = now_utc(), "", "done", None
            usage: dict[str, Any] = {}
            try:
                attempt_messages = (
                    [*full, HumanMessage(retry_instruction)] if attempt > 1 and retry_instruction else full
                )
                reply = model.invoke(attempt_messages)
                text = _text_of(reply).strip()
                usage = getattr(reply, "usage_metadata", None) or {}
                meta = reply.response_metadata
                reason = meta.get("done_reason") or meta.get("finish_reason") or meta.get("stop_reason")
                if reason in {"length", "max_tokens"}:
                    raise InvalidResponse("출력 한도에 도달함")
                if not text:
                    raise InvalidResponse("빈 응답")
                if validate is not None:
                    validate(text)
            except Exception as exc:
                if not isinstance(exc, InvalidResponse) and _unavailable(exc):
                    raise LlmUnavailable(f"{ep.name} 연결 실패: {type(exc).__name__}") from exc
                status = "refused" if isinstance(exc, InvalidResponse) and exc.refused else "failed"
                # 모델 응답·메일·연결 키가 실행 기록의 오류 메시지로 흘러가지 않게 한다.
                error = type(exc).__name__
            cur = conn.execute(
                "INSERT INTO ai_run (stage, endpoint, model, prompt_version, params, started_at, finished_at,"
                " input_tokens, output_tokens, status, error, attempt)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    stage,
                    ep.name,
                    st.model,
                    st.prompt_version,
                    json.dumps(
                        {
                            "effort": st.effort,
                            "max_tokens": st.max_tokens,
                            "num_ctx": st.num_ctx,
                            "thinking": thinking is True,
                        },
                        sort_keys=True,
                    ),
                    started,
                    now_utc(),
                    usage.get("input_tokens"),
                    usage.get("output_tokens"),
                    status,
                    error,
                    attempt,
                ),
            )
            if cur.lastrowid is None:
                raise RuntimeError("실행 기록 번호를 받지 못했다")
            if status == "done" or attempt == attempts:
                return LlmResult(text, cur.lastrowid, st.model, ep.name, status, attempt)
        raise AssertionError("도달할 수 없는 재시도 상태")

    def test_endpoint(self, ep: Endpoint, model: str, effort: str | None = None) -> tuple[bool, float, str]:
        """연결 시험: 메일 내용 없는 짧은 요청을 보내 (성공 여부, 걸린 초, 응답 또는 오류)를 돌려준다.

        추론 모델은 출력 토큰 일부를 생각에 쓰므로 한도를 넉넉히 둔다.
        """
        self._check_allowed("connection_test", ep, DataClass.PUBLIC)
        st = StageConfig(
            stage="connection_test", endpoint=ep.name, model=model, effort=effort, max_tokens=2048
        )
        started = time.perf_counter()
        secret = self.credentials.get(ep.credential_name) if ep.credential_name else None

        def redact(text: str) -> str:
            return text.replace(secret, "[키 제거됨]") if secret else text

        try:
            reply = self._model(ep, st).invoke([HumanMessage("Reply with the single word: pong")])
        except Exception as exc:  # 연결 시험은 실패 원인을 화면에 보여 준다
            return False, round(time.perf_counter() - started, 2), redact(f"{type(exc).__name__}: {exc}")
        return True, round(time.perf_counter() - started, 2), redact(_text_of(reply))[:200]

    def _model(self, ep: Endpoint, st: StageConfig) -> BaseChatModel:
        api_key = self.credentials.get(ep.credential_name) if ep.credential_name else None
        return self.chat_factory(ep, st, api_key)

    def _check_allowed(self, stage: str, ep: Endpoint, data_class: DataClass) -> None:
        if data_class in ep.allowed and not (
            ep.kind == EndpointKind.CODEX_EXEC and data_class != DataClass.PUBLIC
        ):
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
