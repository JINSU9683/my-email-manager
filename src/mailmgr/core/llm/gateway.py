"""LLM 게이트웨이: 기능 모듈이 LLM을 부르는 유일한 창구.

- 기능 모듈은 `invoke(conn, stage, messages)`만 부른다. 단계 설정(endpoint, 모델, effort,
  시스템 프롬프트)은 게이트웨이가 찾는다.
- API 접근 제한은 실행 환경의 네트워크 정책이 담당한다. 데이터 등급으로 호출을 제한하지 않는다.
- 모든 시도는 같은 트랜잭션에 실행 기록(`ai_run`)을 남기고 마지막 번호를 돌려준다.
  AI층 결과는 이 번호를 저장한다.
- 연결은 LangChain `ChatOllama`(로컬 Ollama), `ChatOpenAI`(OpenAI 호환), `ChatGoogleGenerativeAI`(Gemini),
  `ChatAnthropic`(Claude 방식), `ChatCodexExec`(`codex exec`), `ChatClaudeCli`(`claude -p`)로 한다.
  공급사 차이는 여기(모델 생성)와
  `tools.history_message`에서만 다룬다.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sqlite3
import time
import urllib.request
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from functools import cache, lru_cache, partial
from threading import Lock, Thread, current_thread
from typing import Any, Literal, cast
from urllib.parse import urlparse

import httpx
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage, HumanMessage, SystemMessage
from langchain_core.messages.utils import message_chunk_to_message

from mailmgr.core.config import ConfigStore, default_config_store
from mailmgr.core.llm.config import (
    CLI_KINDS,
    Endpoint,
    EndpointKind,
    StageConfig,
    is_local_ollama,
    load_endpoint,
    load_stage,
)
from mailmgr.core.llm.credentials import CredentialStore
from mailmgr.core.llm.prompts import remember_prompt
from mailmgr.core.llm.rate_limit import (
    PROCESS_RATE_LIMITER,
    RateLimited,
    RateLimiter,
    RateStats,
    TestStopped,
    WaitDeadline,
    http_status,
)
from mailmgr.core.llm.runs import KeepsRuns, RunRow, insert_run
from mailmgr.core.llm.streaming import AnswerDelta
from mailmgr.core.llm.tools import (
    ToolCall,
    ToolSpec,
    ToolsUnsupported,
    call_problems,
    cli_tool_schema,
    json_messages,
    json_system,
    native_calls,
    parse_cli_calls,
    parse_json_call,
    unsupported_error,
)
from mailmgr.core.store.db import now_utc

ChatFactory = Callable[[Endpoint, StageConfig, str | None], BaseChatModel]

# 키가 필요 없는 로컬 서버(Ollama 등)에도 클라이언트 라이브러리는 키 문자열을 요구한다.
NO_KEY = "not-needed"
_evaluation_thread: ContextVar[Thread | None] = ContextVar("evaluation_thread", default=None)


@contextmanager
def parallel_evaluation_calls() -> Iterator[Thread]:
    """병렬 평가 칸의 HTTP 중지 신호와 서버 대기 시간을 해당 스레드에 연결한다."""
    owner = current_thread()
    token = _evaluation_thread.set(owner)
    try:
        yield owner
    finally:
        _evaluation_thread.reset(token)


REQUEST_TAG_HEADER = "X-Request-Tag"
REQUEST_TAG_MAX = 128
_TAG_DROP = re.compile(r"[^A-Za-z0-9._-]")


@dataclass
class _RequestTag:
    prefix: str
    sends: int = 0
    lock: Lock = field(default_factory=Lock)

    def next(self) -> str | None:
        with self.lock:
            self.sends += 1
            n = self.sends
        suffix = f"-a{n}"
        return clean_request_tag(self.prefix[: REQUEST_TAG_MAX - len(suffix)] + suffix)


_request_tag: ContextVar[_RequestTag | None] = ContextVar("request_tag", default=None)


_TYPE_DROP = re.compile(r"[^A-Za-z0-9_.]")
CAUSE_TYPES_MAX = 3


def cause_types(exc: BaseException) -> list[str]:
    """감싼 원인 예외의 `최상위모듈.클래스` 이름(최대 3개). 메시지는 담지 않는다(키·메일 글 섞임)."""
    names: list[str] = []
    seen = {id(exc)}
    item = exc.__cause__ or (None if exc.__suppress_context__ else exc.__context__)
    while item is not None and id(item) not in seen and len(names) < CAUSE_TYPES_MAX:
        seen.add(id(item))
        kind = type(item)
        # httpx·httpcore처럼 같은 이름을 쓰는 라이브러리를 가르려고 최상위 모듈 이름을 붙인다.
        if name := _TYPE_DROP.sub("", f"{kind.__module__.split('.')[0]}.{kind.__name__}"):
            names.append(name)
        item = item.__cause__ or (None if item.__suppress_context__ else item.__context__)
    return names


def clean_request_tag(value: str) -> str | None:
    """허용 글자([A-Za-z0-9._-])만 남기고 128자로 자른다. 남는 글자가 없으면 None."""
    tag = _TAG_DROP.sub("", value)[:REQUEST_TAG_MAX]
    return tag or None


@contextmanager
def request_tag_scope(prefix: str) -> Iterator[None]:
    """평가 실행의 문항 하나. 그 안의 요청마다 `<prefix>-a<보낸 순번>` 꼬리표를 붙인다.

    꼬리표를 켠 연결(`request_tag`)에만 붙고, 값에는 실행·회차·문항 번호와 순번만 들어간다.
    route·도구 스레드는 copy_context로 이 값을 물려받아 같은 순번을 함께 센다.
    """
    token = _request_tag.set(_RequestTag(_TAG_DROP.sub("", prefix)))
    try:
        yield
    finally:
        _request_tag.reset(token)


# 연결 시험에서 모델 하나에 주는 시간(초). 큰 모델 하나에 전체 시험이 묶이지 않게 한다.
CONNECTION_TEST_TIMEOUT = 30.0


type CallOutcome = Literal["ok", "retried_429", "rate_limited", "timeout", "server_error", "other"]


@dataclass(frozen=True)
class CallSignal:
    """모델 호출 시도 하나의 결과(평가 칸 자동 조정용). 메시지·응답 글은 담지 않는다."""

    endpoint: str
    outcome: CallOutcome
    # 보낸 시각(time.monotonic, 우리 쪽 분당 한도 대기를 뺀 값)과 보낸 뒤 걸린 초.
    started: float
    seconds: float
    output_tokens: int | None


_call_observers: list[Callable[[CallSignal], None]] = []
_observers_lock = Lock()


@contextmanager
def observe_calls(observer: Callable[[CallSignal], None]) -> Iterator[None]:
    """이 블록 동안 모든 스레드의 모델 호출 시도 결과를 observer에 넘긴다.

    관찰자가 없으면 아무것도 하지 않는다(호출 동작은 바뀌지 않는다).
    """
    with _observers_lock:
        _call_observers.append(observer)
    try:
        yield
    finally:
        with _observers_lock:
            _call_observers.remove(observer)


def _call_outcome(
    status: str, exc: BaseException | None, http_429_count: int, *, clipped: bool = False
) -> CallOutcome:
    """retried_429: 429가 있었지만 다시 보내 성공. rate_limited: 429로 다시 보내기를 다 쓰고 실패.

    clipped: 남은 실행 예산으로 줄인 timeout. 그 시간 초과는 서버 부하가 아니라
    문항 시간이 다 된 것이라 other다.
    """
    if isinstance(exc, RateLimited):
        return "rate_limited"
    if status == "done":
        return "retried_429" if http_429_count else "ok"
    if exc is None:
        return "rate_limited" if http_429_count else "other"
    if _timeout(exc) or any(_timeout(cause) for cause in (exc.__cause__, exc.__context__) if cause):
        return "other" if clipped else "timeout"
    code = http_status(exc)
    return "server_error" if code is not None and code >= 500 else "other"


def _notify_call(signal: CallSignal) -> None:
    with _observers_lock:
        observers = list(_call_observers)
    for observer in observers:
        try:
            observer(signal)
        except Exception as error:  # 관찰자 실패가 모델 호출로 번지지 않게 한다
            logging.getLogger(__name__).warning("llm_call_observer_failed exception=%s", type(error).__name__)


@dataclass(frozen=True)
class LlmResult:
    text: str
    ai_run_id: int
    model: str
    endpoint: str
    status: str = "done"
    attempts: int = 1
    tool_calls: tuple[ToolCall, ...] = ()
    # 표준 방식으로 도구 호출을 받은 시도의 공급사 응답 원본. 이력에는 이것을 넣어 생각 서명 등을 지킨다.
    message: BaseMessage | None = None
    # 마지막 시도가 출력 한도에서 잘려 실패했는가(공급사 오류 포함).
    cut: bool = False
    # reject_calls로 받지 않은 도구 호출의 이유(모델에 돌려줄 문구). 있으면 tool_calls는 비어 있다.
    rejected: tuple[str, ...] = ()


class InvalidResponse(ValueError):
    """단계별 형식 검증 실패. 거부는 끝까지 실패하면 refused로 남긴다."""

    def __init__(self, message: str, *, refused: bool = False) -> None:
        super().__init__(message)
        self.refused = refused


class _StreamingUnsupported(RuntimeError):
    """Retry once through the ordinary recorded send path."""


class LlmUnavailable(KeepsRuns, RuntimeError):
    """연결·서버 쪽 오류. 항목을 실패로 굳히지 않고 작업을 멈춰 나중에 다시 돌게 한다.

    시도 기록은 `runs`에 들고 가며 작업이 되돌려져도 실행기가 다시 남긴다.
    """


class BudgetExhausted(LlmUnavailable):
    """남은 실행 예산으로 줄인 모델 timeout이 끝났다."""


class ContextOverflow(KeepsRuns, RuntimeError):
    """공급사가 문맥 길이 초과로 입력을 거절했다."""

    def __init__(self, message: str, *, retry_chars: int | None = None) -> None:
        super().__init__(message)
        self.retry_chars = retry_chars


TRANSIENT_DELAYS = (5.0, 15.0)
# 사내·외부 연결의 생각 모드 재시도에 더하는 출력 한도(생각 한도가 없을 때). Nemotron 카드 생각은 약 4,600토큰
# 8,192 한도에 10~15%가 끊겼다(2026-11-26 실측).
THINKING_RETRY_TOKENS = 12288
MIN_RETRY_SECONDS = 5.0


_RETRY_LATER_CODES = frozenset({404, 408, 429})  # 모델 없음(설정)·시간 초과·과부하


# 모델의 토크나이저는 모른다. 한국어 입력을 재면 글자당 약 1.4~1.5토큰이라
# 보수적으로 1.5로 어림한다. 로컬 Ollama도 알리지 않고 잘리는 입력이 없도록 같은 예산을 쓴다.
TOKENS_PER_CHAR = 1.5
CONTEXT_MARGIN_TOKENS = 256
MIN_INPUT_CHARS = 500
NO_LIMIT = 10**9
# fit(limit): 변하는 내용(문서·본문)을 limit자 이내로 자른 메시지를 만든다.
Fit = Callable[[int], Sequence[BaseMessage]]

_OVERFLOW_NUMBERS = (
    # transformers 토크나이저 경고는 요청 토큰 수가 한도보다 먼저 나온다.
    (re.compile(r"sequence length[^()]*\((\d+)\s*>\s*(\d+)\)", re.I), False),
    # vLLM은 문맥 한도를 먼저 알린다.
    (re.compile(r"maximum context length is (\d+)\D+?(\d+) tokens", re.I), True),
    # TGI도 한도를 먼저 알린다.
    (re.compile(r"must be <=? ?(\d+)\D+?Given: (\d+)", re.I), True),
)
_OVERFLOW_WORDS = re.compile(
    r"context[_ ]length|maximum (?:context|sequence) length|sequence length"
    r"|too many tokens|prompt is too long",
    re.I,
)
_INPUT_ABORTED_WORDS = ("token repeat limit",)


def context_overflow(detail: str) -> tuple[int, int] | None:
    """길이 초과 오류면 (요청 토큰, 한도 토큰)을 돌려준다. 숫자를 못 읽으면 (0, 0). 아니면 None."""
    for pattern, limit_first in _OVERFLOW_NUMBERS:
        m = pattern.search(detail)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            return (b, a) if limit_first else (a, b)
    return (0, 0) if _OVERFLOW_WORDS.search(detail) else None


def input_aborted(message: str) -> bool:
    """서버가 입력 탓에 생성을 끊었다고 알리는 오류인가. 문구는 기록하지 않고 분류에만 쓴다."""
    detail = message.casefold()
    return any(word in detail for word in _INPUT_ABORTED_WORDS)


def _chat_template(ep: Endpoint) -> bool:
    """생각 모드를 chat_template_kwargs로 켜고 끄는 사내·외부 OpenAI 호환 연결."""
    return (
        ep.kind == EndpointKind.OPENAI
        and not is_local_ollama(ep)
        and urlparse(ep.base_url).hostname != "api.openai.com"
    )


def input_limit(st: StageConfig, *, ratio: float = TOKENS_PER_CHAR) -> int:
    """연결 종류에 관계없이 변하는 내용에 쓸 수 있는 글자 수."""
    system = len(st.system_prompt or "") + len(st.retry_prompt or "")
    tokens = st.num_ctx - st.max_tokens - CONTEXT_MARGIN_TOKENS - system * ratio
    return max(MIN_INPUT_CHARS, int(tokens / ratio))


def input_chars(st: StageConfig, *, ratio: float = TOKENS_PER_CHAR) -> int:
    return int((st.num_ctx - st.max_tokens - CONTEXT_MARGIN_TOKENS) / ratio)


def _shrunk(limit: int, sent_chars: int, overflow: tuple[int, int], st: StageConfig) -> int:
    requested, allowed = overflow
    ratio = 0.5
    if requested > 0 and allowed > 0:
        ratio = max(0.1, (allowed - st.max_tokens - CONTEXT_MARGIN_TOKENS) / requested * 0.9)
    return max(MIN_INPUT_CHARS // 2, int(min(limit, sent_chars) * ratio))


def _chars(messages: Sequence[BaseMessage]) -> int:
    return sum(len(m.content) if isinstance(m.content, str) else len(str(m.content)) for m in messages)


def default_model_lister(ep: Endpoint, api_key: str | None) -> list[str]:
    """연결이 제공하는 모델 이름 목록(OpenAI 호환 /models, Anthropic 모델 목록)."""
    if ep.kind == EndpointKind.ANTHROPIC:
        import anthropic

        client = anthropic.Anthropic(
            base_url=ep.base_url, api_key=api_key or NO_KEY, timeout=20, max_retries=0
        )
        return sorted(m.id for m in client.models.list(limit=1000))
    import openai

    base = ep.base_url.rstrip("/")
    if is_local_ollama(ep) and not base.endswith("/v1"):
        base += "/v1"
    oa = openai.OpenAI(base_url=base, api_key=api_key or NO_KEY, timeout=20, max_retries=0)
    return sorted(m.id for m in oa.models.list())


ModelLister = Callable[[Endpoint, str | None], list[str]]


def _unavailable(exc: Exception) -> bool:
    """메일 항목 탓이 아닌 오류인가. Ollama가 꺼져 있을 때 모든 항목이 failed로 굳으면 안 된다."""
    if isinstance(exc, (OSError, httpx.TransportError)):
        return True
    code = getattr(exc, "status_code", None)
    code = code if isinstance(code, int) else http_status(exc)
    if isinstance(code, int) and 500 <= code < 600 and input_aborted(str(exc)):
        return False
    if isinstance(code, int) and (code >= 500 or code in _RETRY_LATER_CODES or code < 0):
        return True
    name = type(exc).__name__
    return "Connection" in name or "Timeout" in name


def _timeout(exc: BaseException | None) -> bool:
    return isinstance(exc, (TimeoutError, httpx.TimeoutException)) or "Timeout" in type(exc).__name__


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


def _gemini_thinking_level(st: StageConfig) -> str | None:
    """Gemini 3·4는 추론을 끌 수 없어 '생각 끔'은 모든 모델이 받는 가장 낮은 단계(low)로 보낸다.

    `minimal`은 Pro 모델이 받지 않는다. xhigh/max는 공통 최고 단계인 high로 보낸다.
    """
    if st.thinking is False:
        return "low"
    if st.effort:
        return "high" if st.effort in {"xhigh", "max"} else st.effort
    return None


def _gemini_chat(st: StageConfig, api_key: str | None) -> BaseChatModel:
    from langchain_google_genai import ChatGoogleGenerativeAI

    # 저장한 주소(OpenAI 호환 API)는 모델 목록 조회에만 쓴다. 대화는 공식 API로 보내 생각 서명을 지킨다.
    kwargs: dict[str, Any] = {
        "model": st.model,
        "google_api_key": api_key or NO_KEY,
        "max_output_tokens": st.max_tokens,
        "timeout": st.timeout,
        # Google SDK는 0을 "기본 재시도"로 읽는다. 1이면 한 번만 보낸다(재시도는 게이트웨이가 맡음).
        "max_retries": 1,
    }
    if st.temperature is not None:
        kwargs["temperature"] = st.temperature
    level = _gemini_thinking_level(st)
    if level:
        kwargs["reasoning_effort"] = level  # 요청의 thinking_level
    if st.response_format:
        kwargs["response_mime_type"] = "application/json"
    return ChatGoogleGenerativeAI(**kwargs)


def default_chat_factory(ep: Endpoint, st: StageConfig, api_key: str | None) -> BaseChatModel:
    if ep.kind == EndpointKind.GEMINI:
        return _gemini_chat(st, api_key)
    if ep.kind == EndpointKind.OPENAI:
        if is_local_ollama(ep):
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
                temperature=st.temperature,
                client_kwargs={"timeout": st.timeout},
            )
        kwargs: dict[str, Any] = {
            "model": st.model,
            "base_url": ep.base_url,
            "api_key": api_key or NO_KEY,
            # Custom OpenAI-compatible endpoints otherwise omit the usage request.
            "stream_usage": True,
            "max_tokens": st.max_tokens,
            "timeout": st.timeout,
            "max_retries": 0,  # 실제 전송별 예약·429 재시도는 게이트웨이가 맡는다.
        }
        if st.temperature is not None:
            kwargs["temperature"] = st.temperature
        if st.effort:
            kwargs["reasoning_effort"] = st.effort
        if st.response_format:
            kwargs["model_kwargs"] = {"response_format": {"type": "json_object"}}
        if urlparse(ep.base_url).hostname != "api.openai.com":
            # NVIDIA·vLLM·SGLang 계열의 대화 템플릿 규약. 기본으로 생각을 켜는 모델(Nemotron 등)을 끄고 켠다.
            # 생각 분량은 reasoning_budget만 줄였고 reasoning_effort는 Nemotron에 효과가 없었다(2026-11-26).
            template: dict[str, Any] = {}
            if st.thinking is not None:
                template["enable_thinking"] = st.thinking
            if st.thinking_budget and st.thinking is not False:
                template["reasoning_budget"] = st.thinking_budget
            if template:
                kwargs["extra_body"] = {"chat_template_kwargs": template}
        return _chat_openai_class()(**kwargs)
    if ep.kind == EndpointKind.CODEX_EXEC:
        from mailmgr.core.llm.codex import ChatCodexExec

        return ChatCodexExec(executable=ep.base_url, model=st.model, effort=st.effort, timeout=st.timeout)
    if ep.kind == EndpointKind.CLAUDE_CLI:
        from mailmgr.core.llm.claude_cli import ChatClaudeCli

        return ChatClaudeCli(executable=ep.base_url, model=st.model, effort=st.effort, timeout=st.timeout)
    from langchain_anthropic import ChatAnthropic

    kwargs = {
        "model": st.model,
        "base_url": ep.base_url,
        "api_key": api_key or NO_KEY,
        "max_tokens": st.max_tokens,
        "timeout": st.timeout,
        "max_retries": 0,
    }
    if st.temperature is not None:
        kwargs["temperature"] = st.temperature
    if st.effort:
        kwargs["reasoning_effort"] = st.effort  # 요청의 output_config.effort로 들어간다
    return ChatAnthropic(**kwargs)


class LlmGateway:
    def __init__(
        self,
        credentials: CredentialStore,
        chat_factory: ChatFactory = default_chat_factory,
        model_lister: ModelLister = default_model_lister,
        *,
        config: ConfigStore | None = None,
        rate_limiter: RateLimiter | None = None,
    ) -> None:
        self.config = config or default_config_store()
        self.credentials = credentials
        self.chat_factory = chat_factory
        self.model_lister = model_lister
        self.rate_limiter = rate_limiter or PROCESS_RATE_LIMITER

    def _rate_key(self, ep: Endpoint) -> tuple[str, str]:
        return str(self.config.config_dir.resolve()), ep.name

    def invoke(
        self,
        conn: sqlite3.Connection,
        stage: str,
        messages: Sequence[BaseMessage],
        validate: Callable[[str], object] | None = None,
        retry_instruction: str | None = None,
        fit: Fit | None = None,
        *,
        wait_limit: float | None = None,
        tools: Sequence[ToolSpec] | None = None,
        server_wait: bool = False,
        cancelled: Callable[[], bool] | None = None,
        on_delta: Callable[[str], None] | None = None,
        on_body_delta: Callable[[str], None] | None = None,
        on_thinking: Callable[[str], None] | None = None,
    ) -> LlmResult:
        """단계 모델을 부른다.

        fit이 있으면 입력을 문맥 길이에 맞춰 줄이고, 길이 초과로 거부되면 더 줄여 다시 보낸다.
        """
        return self.prepare(
            stage,
            messages,
            validate,
            retry_instruction,
            fit,
            wait_limit=wait_limit,
            tools=tools,
            server_wait=server_wait,
            cancelled=cancelled,
            on_delta=on_delta,
            on_body_delta=on_body_delta,
            on_thinking=on_thinking,
        ).run(partial(insert_run, conn))

    def prepare(
        self,
        stage: str,
        messages: Sequence[BaseMessage],
        validate: Callable[[str], object] | None = None,
        retry_instruction: str | None = None,
        fit: Fit | None = None,
        *,
        wait_limit: float | None = None,
        tools: Sequence[ToolSpec] | None = None,
        server_wait: bool = False,
        cancelled: Callable[[], bool] | None = None,
        on_delta: Callable[[str], None] | None = None,
        on_body_delta: Callable[[str], None] | None = None,
        on_thinking: Callable[[str], None] | None = None,
        input_ratio: float = TOKENS_PER_CHAR,
        report_overflow: bool = False,
        allow_extra_output: bool = True,
        route: tuple[StageConfig, Endpoint] | None = None,
        free_text: bool = False,
        think_first: bool = False,
        reject_calls: bool = False,
    ) -> LlmCall:
        """단계 설정을 읽고 호출을 만든다. 모델 호출은 돌려준 객체가 한다.

        free_text면 도구 정의는 그대로 보내되(앞부분이 같아 캐시가 맞게) 응답을 JSON으로 강제하지 않고,
        도구 호출 꼴이 아닌 글이나 빈 글도 실패로 보지 않는다(대화 요약 호출).

        reject_calls면 도구 호출 형식 오류(없는 도구 이름, 깨진 인자·호출 JSON)를 다시 보내지 않고
        `LlmResult.rejected`에 이유를 담아 돌려준다. 호출하는 쪽이 모델에게 이유를 알려 다시 부르게 한다.

        쓰기 트랜잭션 밖에서 `LlmCall.run_detached()`로 부르고, 트랜잭션 안에서 `save(conn)`으로 실행 기록을
        남기면 LLM 응답을 기다리는 동안 DB 쓰기 잠금을 잡지 않는다.
        """
        if route is None:
            st = load_stage(self.config, stage)
            ep = load_endpoint(self.config, st.endpoint)
        else:
            st, ep = route
        if not allow_extra_output:
            st = replace(st, retry_thinking=False)
        if tools and ep.kind not in CLI_KINDS and st.tool_mode == "json" and not free_text:
            st = replace(st, response_format="json")
        retry_instruction = st.retry_prompt if st.retry_prompt is not None else retry_instruction
        remember_prompt(self.config, st)

        # 모델 객체는 실제로 부를 때 만든다(밖에서 부르는 호출을 다시 준비해도 연결을 새로 만들지 않는다).
        def model(config: StageConfig, remaining: float | None) -> BaseChatModel:
            timed = (
                replace(config, timeout=min(config.timeout, max(0.001, remaining)))
                if remaining is not None
                else config
            )
            return self._model(ep, timed)

        return LlmCall(
            stage,
            st,
            ep,
            model,
            messages,
            validate,
            retry_instruction,
            fit,
            self.rate_limiter,
            self._rate_key(ep),
            wait_limit,
            tools,
            server_wait=server_wait,
            cancelled=cancelled,
            on_delta=on_delta,
            on_body_delta=on_body_delta,
            on_thinking=on_thinking,
            input_ratio=input_ratio,
            report_overflow=report_overflow,
            free_text=free_text,
            think_first=think_first,
            reject_calls=reject_calls,
        )

    def input_chars(self, stage: str, *, ratio: float = TOKENS_PER_CHAR) -> int:
        """시스템·도구 설명까지 포함한 입력 예산. 로컬 연결에도 같은 식을 쓴다."""
        st = load_stage(self.config, stage)
        return input_chars(st, ratio=ratio)

    def test_endpoint(
        self,
        ep: Endpoint,
        model: str,
        effort: str | None = None,
        *,
        notify: Callable[[float | None], None] | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> tuple[bool, float, str]:
        """연결 시험: 메일 내용 없는 짧은 요청을 보내 (성공 여부, 걸린 초, 응답 또는 오류)를 돌려준다.

        추론 모델은 출력 토큰 일부를 생각에 쓰므로 한도를 넉넉히 둔다.
        """
        st = StageConfig(
            stage="connection_test",
            endpoint=ep.name,
            model=model,
            effort=effort,
            max_tokens=2048,
            timeout=CONNECTION_TEST_TIMEOUT,
        )
        started = time.perf_counter()
        secret = self.credentials.get(ep.credential_name) if ep.credential_name else None

        def redact(text: str) -> str:
            return text.replace(secret, "[키 제거됨]") if secret else text

        try:
            chat = self._model(ep, st)

            def ping(_: float | None) -> BaseMessage:
                messages = [HumanMessage("Reply with the single word: pong")]
                if ep.kind in CLI_KINDS:
                    return chat.invoke(messages, cancelled=cancelled)
                return chat.invoke(messages)

            reply = self.rate_limiter.call(
                self._rate_key(ep),
                ep.rpm,
                ping,
                notify=notify,
                cancelled=cancelled,
            )
        except Exception as exc:  # 연결 시험은 실패 원인을 화면에 보여 준다
            return False, round(time.perf_counter() - started, 2), redact(f"{type(exc).__name__}: {exc}")
        return True, round(time.perf_counter() - started, 2), redact(_text_of(reply))[:200]

    async def atest_endpoint(
        self,
        ep: Endpoint,
        model: str,
        effort: str | None = None,
        *,
        notify: Callable[[float | None], None] | None = None,
        cancelled: Callable[[], bool] | None = None,
        timeout: float = CONNECTION_TEST_TIMEOUT,
    ) -> tuple[bool, float, str]:
        """test_endpoint와 같은 시험을 끊을 수 있게 한다(초기 구축 설계 "시험 중지와 시간 상한").

        HTTP 연결은 비동기 호출 작업으로 보내고, 중지 신호나 시간 상한이 오면 작업을 취소해 연결을 닫는다.
        스레드에서 동기 호출을 기다리면 큰 모델이 답할 때까지 중지가 걸리지 않았다. CLI 연결은 프로세스를
        끝내는 기존 경로(cancelled·timeout)를 쓴다.
        """
        if ep.kind in CLI_KINDS:
            return await asyncio.to_thread(
                self.test_endpoint, ep, model, effort, notify=notify, cancelled=cancelled
            )
        st = StageConfig(
            stage="connection_test",
            endpoint=ep.name,
            model=model,
            effort=effort,
            max_tokens=2048,
            timeout=timeout,
        )
        started = time.perf_counter()
        # 자격 증명 읽기와 모델 만들기(첫 호출은 import 포함)는 이벤트 루프 밖에서 한다(응답성 지침).
        secret = (
            await asyncio.to_thread(self.credentials.get, ep.credential_name) if ep.credential_name else None
        )

        def finish(ok: bool, text: str) -> tuple[bool, float, str]:
            text = text.replace(secret, "[키 제거됨]") if secret else text
            return ok, round(time.perf_counter() - started, 2), text

        stopped = cancelled or (lambda: False)
        try:
            chat = await asyncio.to_thread(self._model, ep, st)
            # 요청 한도 자리만 먼저 받는다(대기 중 중지도 여기서 걸린다). 보내기는 아래 비동기 작업이 한다.
            await asyncio.to_thread(
                self.rate_limiter.call,
                self._rate_key(ep),
                ep.rpm,
                lambda _: None,
                notify=notify,
                cancelled=cancelled,
            )
            if stopped():
                return finish(False, "중지함")
            task = asyncio.ensure_future(chat.ainvoke([HumanMessage("Reply with the single word: pong")]))
            deadline = time.perf_counter() + timeout
            while not task.done():
                await asyncio.wait({task}, timeout=min(0.1, max(0.0, deadline - time.perf_counter())))
                if task.done():
                    break
                if stopped() or time.perf_counter() >= deadline:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                    return finish(False, "중지함" if stopped() else f"시간 초과({timeout:g}초)")
            reply = task.result()
        except Exception as exc:  # 연결 시험은 실패 원인을 화면에 보여 준다
            if stopped():
                return finish(False, "중지함")
            return finish(False, f"{type(exc).__name__}: {exc}")
        return finish(True, _text_of(reply)[:200])

    def list_models(
        self,
        ep: Endpoint,
        *,
        notify: Callable[[float | None], None] | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> list[str]:
        """연결의 모델 목록(메일 내용 없는 요청). 목록 API가 없으면 NotImplementedError."""
        if ep.kind in CLI_KINDS:
            raise NotImplementedError("모델 목록을 주지 않는 연결입니다")
        api_key = self.credentials.get(ep.credential_name) if ep.credential_name else None
        return self.rate_limiter.call(
            self._rate_key(ep),
            ep.rpm,
            lambda _: self.model_lister(ep, api_key),
            notify=notify,
            cancelled=cancelled,
        )

    def _model(self, ep: Endpoint, st: StageConfig) -> BaseChatModel:
        api_key = self.credentials.get(ep.credential_name) if ep.credential_name else None
        return self.chat_factory(ep, st, api_key)


def _text_of(reply: BaseMessage) -> str:
    if isinstance(reply, AIMessage):
        return reply.text
    return str(reply.content)


def _thinking_text(chunk: AIMessageChunk) -> str:
    """스트림 조각의 생각 글. Ollama·호환 서버는 reasoning_content, Claude는 thinking 블록에 싣는다."""
    value = chunk.additional_kwargs.get("reasoning_content")
    if isinstance(value, str):
        return value
    if isinstance(chunk.content, list):
        return "".join(
            block["thinking"]
            for block in chunk.content
            if isinstance(block, dict)
            and block.get("type") == "thinking"
            and isinstance(block.get("thinking"), str)
        )
    return ""


@cache
def _chat_openai_class() -> type[BaseChatModel]:
    from langchain_openai import ChatOpenAI

    class ChatOpenAICompatible(ChatOpenAI):
        """vLLM·SGLang·NVIDIA 등이 스트림 델타의 비표준 필드로 보내는 생각 글을 꺼낸다.

        ChatOpenAI는 `reasoning_content`·`reasoning`을 버린다. 꺼낸 글은 additional_kwargs에만 두며,
        ChatOpenAI는 이 키를 다음 요청 이력으로 보내지 않는다.
        """

        def _convert_chunk_to_generation_chunk(
            self,
            chunk: dict[str, Any],
            default_chunk_class: type,
            base_generation_info: dict[str, Any] | None,
        ) -> Any:
            generation = super()._convert_chunk_to_generation_chunk(
                chunk, default_chunk_class, base_generation_info
            )
            choices = chunk.get("choices") or []
            if generation is not None and choices:
                delta = choices[0].get("delta") or {}
                value = delta.get("reasoning_content") or delta.get("reasoning")
                if isinstance(value, str) and value:
                    generation.message.additional_kwargs["reasoning_content"] = value
            return generation

    return ChatOpenAICompatible


@dataclass
class DetachedResult:
    """DB 없이 끝낸 호출. save(conn)이 실행 기록을 남기고 바로 부른 것과 같은 결과·예외를 돌려준다."""

    rows: list[RunRow]
    result: LlmResult | None
    error: Exception | None = None

    def save(self, conn: sqlite3.Connection) -> LlmResult:
        last = 0
        for row in self.rows:
            last = insert_run(conn, row)
        if self.error is not None:
            raise self.error
        if self.result is None:
            raise AssertionError("결과 없는 호출")
        return replace(self.result, ai_run_id=last)


class LlmCall:
    """설정을 읽은 단계 호출 하나. 재시도·문맥 길이 맞추기·응답 검증을 하며 시도마다 기록 한 줄을 남긴다."""

    def __init__(
        self,
        stage: str,
        st: StageConfig,
        ep: Endpoint,
        model: Callable[[StageConfig, float | None], BaseChatModel],
        messages: Sequence[BaseMessage],
        validate: Callable[[str], object] | None,
        retry_instruction: str | None,
        fit: Fit | None,
        rate_limiter: RateLimiter,
        rate_key: tuple[str, str],
        wait_limit: float | None,
        tools: Sequence[ToolSpec] | None = None,
        *,
        server_wait: bool = False,
        cancelled: Callable[[], bool] | None = None,
        on_delta: Callable[[str], None] | None = None,
        on_body_delta: Callable[[str], None] | None = None,
        on_thinking: Callable[[str], None] | None = None,
        input_ratio: float = TOKENS_PER_CHAR,
        report_overflow: bool = False,
        free_text: bool = False,
        think_first: bool = False,
        reject_calls: bool = False,
    ) -> None:
        """server_wait이면 서버 429를 기다리고 그 시간을 wait_limit에서 빼 준다(질문 에이전트)."""
        self.stage, self.st, self.ep, self.model = stage, st, ep, model
        self.server_wait = server_wait
        self.messages, self.validate, self.retry_instruction, self.fit = (
            messages,
            validate,
            retry_instruction,
            fit,
        )
        self.rate_limiter, self.rate_key, self.wait_limit = rate_limiter, rate_key, wait_limit
        self.tools = tuple(tools or ())
        self.cli = ep.kind in CLI_KINDS
        self.server_wait_thread = _evaluation_thread.get()
        self.cancelled = cancelled if self.cli or self.server_wait_thread is not None else None
        self.on_delta = on_delta
        self.on_body_delta = on_body_delta
        self.on_thinking = on_thinking
        self.input_ratio = input_ratio
        self.report_overflow = report_overflow
        self.free_text = free_text
        self.think_first = think_first
        self.reject_calls = reject_calls
        self._stream_sends = 0
        self._stream_disabled = False

    def run_detached(self) -> DetachedResult:
        """DB 연결 없이 모델을 부른다(보조 스레드에서 불러도 된다). 기록은 save(conn) 때 쓴다."""
        rows: list[RunRow] = []

        def keep(row: RunRow) -> int:
            rows.append(row)
            return 0

        try:
            return DetachedResult(rows, self.run(keep))
        except Exception as exc:  # 바로 부른 경우처럼 쓰기 단계에서 다시 낸다
            return DetachedResult(rows, None, exc)

    def run(self, record: Callable[[RunRow], int]) -> LlmResult:
        st, ep, fit = self._first_stage(), self.ep, self.fit
        limiter = self.rate_limiter
        deadline = limiter.clock() + self.wait_limit if self.wait_limit is not None else None
        base_server = limiter.server_delay(thread=self.server_wait_thread) if self.server_wait else 0.0

        def shifted_deadline() -> float | None:
            if deadline is None or not self.server_wait:
                return deadline
            return deadline + limiter.server_delay(thread=self.server_wait_thread) - base_server

        model = self.model(st, None)
        system: list[BaseMessage] = [SystemMessage(st.system_prompt)] if st.system_prompt else []
        if self.tools and (self.cli or st.tool_mode == "json"):
            system = json_system(st.system_prompt, self.tools, cli=self.cli)
        limit = input_limit(st, ratio=self.input_ratio) if fit is not None else NO_LIMIT
        body = list(fit(limit)) if fit is not None else list(self.messages)
        full = [*system, *body]
        attempts = st.retries + 1
        sent: list[RunRow] = []
        attempt, resend = 1, 0
        clipped = False
        format_retry = False
        actual, chat = st, model
        sends = 0

        def send(messages: Sequence[BaseMessage], remaining: float | None) -> BaseMessage:
            nonlocal clipped, actual, chat, sends
            clipped = remaining is not None and remaining < st.timeout
            # 연결·429 재전송은 원래 설정. think_first이거나 형식 검증 직후의 첫 전송은 생각 모드를 올린다.
            use_thinking = self.think_first or (format_retry and resend == 0 and sends == 0)
            actual = self._retry_stage(model, st) if use_thinking else st
            chat = self.model(actual, remaining) if remaining is not None or actual != st else model
            sends += 1
            return self._send(chat, messages)

        while attempt <= attempts:
            started, text, status, error = now_utc(), "", "done", None
            sent_clock = time.monotonic()
            caught: BaseException | None = None
            usage: dict[str, Any] = {}
            tool_calls: tuple[ToolCall, ...] = ()
            rejected: tuple[str, ...] = ()
            original: BaseMessage | None = None
            tools_error: ToolsUnsupported | None = None
            stats = RateStats()
            # 호출을 멈추는 예외. 실제로 보낸 시도면 기록을 남기고, 그때까지의 기록을 들려 보낸다.
            stop: KeepsRuns | None = None
            clipped = False
            sends = 0
            invalid = interrupted = streaming_fallback = False
            cut = False

            try:
                attempt_messages = (
                    [*full, HumanMessage(self.retry_instruction)]
                    if attempt > 1 and self.retry_instruction
                    else full
                )
                # 앞 시도에서 서버 429로 기다린 시간만큼 마감을 미룬다.
                reply = limiter.call(
                    self.rate_key,
                    ep.rpm,
                    partial(send, attempt_messages),
                    deadline=shifted_deadline(),
                    stats=stats,
                    server_wait=self.server_wait,
                    server_wait_thread=self.server_wait_thread,
                    cancelled=self.cancelled,
                )
                invalid = True  # 여기부터의 실패는 모델 전송이 아닌 응답 형식·단계 검증이다.
                text = _text_of(reply).strip()
                usage = getattr(reply, "usage_metadata", None) or {}
                meta = reply.response_metadata
                reason = meta.get("done_reason") or meta.get("finish_reason") or meta.get("stop_reason")
                # Gemini는 대문자(MAX_TOKENS)로 준다.
                if str(reason).lower() in {"length", "max_tokens"}:
                    cut = True
                    raise InvalidResponse("출력 한도에 도달함")
                if self.tools:
                    try:
                        if self.cli:
                            tool_calls = parse_cli_calls(text)
                        elif st.tool_mode == "json":
                            tool_calls = parse_json_call(text)
                        else:
                            tool_calls = native_calls(reply)
                            original = reply if tool_calls else None
                        if any(c.name not in {t.name for t in self.tools} for c in tool_calls):
                            raise ValueError("등록되지 않은 도구")
                    except ValueError:
                        if self.reject_calls:
                            json_mode = st.tool_mode == "json"
                            rejected = call_problems(
                                reply, text, self.tools, cli=self.cli, json_mode=json_mode
                            )
                            tool_calls, original = (), None
                        elif not self.free_text:
                            raise InvalidResponse("도구 호출 형식 오류") from None
                        # 글로 받는 호출: 도구 호출 꼴이 아니면 글 답이다.
                        tool_calls, original = (), None
                if not text and not tool_calls and not rejected and not self.free_text:
                    raise InvalidResponse("빈 응답")
                if self.cli and not self.tools and st.response_format == "json":
                    try:
                        if not isinstance(json.loads(text), dict):
                            raise ValueError
                    except ValueError:
                        raise InvalidResponse("JSON 객체 형식 오류") from None
                if self.validate is not None:
                    self.validate(text)
            except TestStopped:
                if not self.cli and self.cancelled is None:
                    raise
                if not sends:
                    raise InterruptedError("stopped") from None
                interrupted, status, error = True, "failed", "TestStopped"
            except RateLimited as exc:
                limited: RateLimited | BudgetExhausted = exc
                if self.server_wait and isinstance(exc, WaitDeadline):
                    # 서버 대기를 빼고도 보내기 전에 마감이 지났다. 서버 거부가 아니라 예산이 끝난 호출이다.
                    limited = BudgetExhausted("요청 대기 중 호출 마감")
                if not stats.http_429_count:
                    # 보내기 전에 자리가 나지 않았다. 호출이 없었으므로 기록하지 않는다.
                    limited.runs = sent
                    if limited is exc:
                        raise
                    raise limited from None
                stop, status, error = (
                    limited,
                    "failed",
                    "RateLimited" if limited is exc else "BudgetExhausted",
                )
                caught = limited
            except Exception as exc:
                caught = exc
                streaming_fallback = isinstance(exc, _StreamingUnsupported)
                # OpenAI 호환 SDK는 출력 한도에서 잘린 응답을 예외로 알린다.
                cut = cut or type(exc).__name__ == "LengthFinishReasonError"
                if isinstance(exc, ToolsUnsupported):
                    tools_error = exc
                overflow = None if isinstance(exc, InvalidResponse) else context_overflow(str(exc))
                if overflow is not None and self.report_overflow:
                    safe = input_limit(st)
                    stop = ContextOverflow(
                        "context_full", retry_chars=_shrunk(safe, _chars(body), overflow, st)
                    )
                elif overflow is not None and fit is not None:
                    # 문맥 길이 초과: 서버가 알려 준 길이 비율로 줄여 다음 시도에 쓴다(메일 탓이 아님).
                    limit = _shrunk(limit, _chars(body), overflow, st)
                    body = list(fit(limit))
                    full = [*system, *body]
                elif not isinstance(exc, InvalidResponse) and _unavailable(exc):
                    failure = BudgetExhausted if clipped and _timeout(exc) else LlmUnavailable
                    stop = failure(f"{ep.name} 연결 실패: {type(exc).__name__}")
                    stop.__cause__ = exc
                status = "refused" if isinstance(exc, InvalidResponse) and exc.refused else "failed"
                # 모델 응답·메일·연결 키가 실행 기록의 오류 메시지로 흘러가지 않게 한다.
                error = type(exc).__name__
            params: dict[str, Any] = {
                "effort": st.effort,
                "max_tokens": actual.max_tokens,
                "num_ctx": st.num_ctx,
                "thinking": getattr(chat, "reasoning", None) is True or actual.thinking is True,
                "waited_seconds": round(stats.waited_seconds, 3),
                "http_429_count": stats.http_429_count,
                "resend": resend,
            }
            if stats.events_429:
                # 429마다 정해진 숫자 칸만(헤더 원문은 남기지 않는다).
                params["rate_429"] = stats.events_429
            if caught is not None and (causes := cause_types(caught)):
                params["cause_types"] = causes
            row: RunRow = (
                self.stage,
                ep.name,
                st.model,
                st.prompt_version,
                json.dumps(params, sort_keys=True),
                started,
                now_utc(),
                usage.get("input_tokens"),
                usage.get("output_tokens"),
                status,
                error,
                attempt,
                (usage.get("input_token_details") or {}).get("cache_read"),
            )
            run_id = record(row)
            sent.append(row)
            if _call_observers:
                sent_at = sent_clock + stats.waited_seconds
                _notify_call(
                    CallSignal(
                        ep.name,
                        _call_outcome(status, caught, stats.http_429_count, clipped=clipped),
                        sent_at,
                        max(0.0, time.monotonic() - sent_at),
                        usage.get("output_tokens"),
                    )
                )
            if streaming_fallback:
                continue
            if interrupted:
                raise InterruptedError("stopped")
            if tools_error is not None:
                raise tools_error from None
            if stop is not None:
                stop.runs = sent
                if isinstance(stop, LlmUnavailable) and not isinstance(stop, BudgetExhausted):
                    # 429로 미룬 마감까지 반영하며, 최소 호출 시간까지 확보될 때만 다시 보낸다.
                    shifted = shifted_deadline()
                    if resend < len(TRANSIENT_DELAYS) and not (self.cli and _timeout(stop.__cause__)):
                        delay = TRANSIENT_DELAYS[resend]
                        if shifted is None or limiter.clock() + delay + MIN_RETRY_SECONDS <= shifted:
                            try:
                                limiter.wait(delay, cancelled=self.cancelled)
                            except TestStopped:
                                raise InterruptedError("stopped") from None
                            resend += 1
                            continue
                raise stop
            if status == "done" or attempt == attempts:
                done = status == "done"
                return LlmResult(
                    text,
                    run_id,
                    st.model,
                    ep.name,
                    status,
                    attempt,
                    tool_calls if done else (),
                    original if done else None,
                    cut=cut and not done,
                    rejected=rejected if done else (),
                )
            attempt += 1
            resend = 0
            # 출력 한도 끊김도 생각 모드 재시도 대상이다(OpenAI SDK는 끊김을 예외로 알린다).
            format_retry = invalid or cut
        raise AssertionError("도달할 수 없는 재시도 상태")

    def _first_stage(self) -> StageConfig:
        st = self.st
        # 사내·외부 연결의 생각 기본값은 서버가 정한다(Nemotron은 켬). 재시도 생각 모드 단계는 첫 시도에 끈다.
        if st.retry_thinking and st.thinking is None and _chat_template(self.ep):
            return replace(st, thinking=False)
        return st

    def _retry_stage(self, model: BaseChatModel, st: StageConfig) -> StageConfig:
        from langchain_ollama import ChatOllama

        if st.retry_thinking and st.thinking is False and _chat_template(self.ep):
            extra = st.thinking_budget or THINKING_RETRY_TOKENS
            return replace(st, thinking=True, max_tokens=st.max_tokens + extra)
        # 임의의 호환 API에는 기능 조회 규약이 없다. 명시적으로 확인할 수 있는 모델만 바꾼다.
        if st.retry_thinking and st.thinking is False and isinstance(model, ChatOllama):
            try:
                if is_local_ollama(self.ep) and _ollama_supports_thinking(self.ep.base_url, st.model):
                    return replace(st, thinking=True, max_tokens=max(st.max_tokens, 2048))
            except (OSError, ValueError):
                pass
        return st

    def _send(self, chat: BaseChatModel, messages: Sequence[BaseMessage]) -> BaseMessage:
        if self.cli:
            schema = None
            if self.tools:
                schema = cli_tool_schema(self.tools)
                messages = json_messages(messages)
            # JSON 응답 단계에는 스키마를 주지 않는다. 속성 없는 객체 스키마를 Codex는 거부하고(400
            # invalid_json_schema) Claude는 빈 객체 {}를 돌려준다(2026-11-20 실측).
            # 프롬프트와 단계 검증에 맡긴다.
            return chat.invoke(messages, output_schema=schema, cancelled=self.cancelled)
        if self.tools and self.st.tool_mode == "json":
            return self._invoke(chat, json_messages(messages), wrapped=True)
        if self.tools:
            try:
                return self._invoke(chat.bind_tools([t.native() for t in self.tools]), messages)
            except Exception as exc:
                if unsupported_error(exc):
                    raise ToolsUnsupported("도구 호출 방식을 JSON으로 바꾸세요") from None
                raise
        return self._invoke(chat, messages)

    def _tag_kwargs(self) -> dict[str, Any]:
        """평가 실행이고 꼬리표를 켠 OpenAI 호환 연결이면 이번 전송의 꼬리표 헤더를 준다."""
        state = _request_tag.get()
        if state is None or not self.ep.request_tag or self.ep.kind != EndpointKind.OPENAI:
            return {}
        tag = state.next()
        return {"extra_headers": {REQUEST_TAG_HEADER: tag}} if tag else {}

    def _invoke(self, chat: Any, messages: Sequence[BaseMessage], *, wrapped: bool = False) -> BaseMessage:
        streams = not self._stream_disabled and self.ep.kind in {EndpointKind.OPENAI, EndpointKind.ANTHROPIC}
        local = is_local_ollama(self.ep)
        # 로컬 Ollama 표준 도구는 도구 호출이 끝에 한 조각으로 와서 초안을 흘리지 않는다.
        callback = self.on_delta if streams and not (local and not wrapped) else None
        # 로컬 Ollama는 생각을 켠 모델 객체일 때만 스트리밍한다(꺼져 있으면 지금처럼 한 번에 받는다).
        thinking = (
            self.on_thinking
            if streams and (not local or getattr(getattr(chat, "bound", chat), "reasoning", None) is True)
            else None
        )
        extra = self._tag_kwargs()
        if callback is None and thinking is None:
            return cast(BaseMessage, chat.invoke(messages, **extra))
        if callback is not None:
            if self._stream_sends:
                # Empty delta is an out-of-band reset; answer characters are never empty.
                callback("")
            self._stream_sends += 1
        parser = AnswerDelta(wrapped=True)
        tools: dict[int, dict[str, Any]] = {}
        total: AIMessageChunk | None = None
        try:
            for chunk in chat.stream(messages, **extra):
                if not isinstance(chunk, AIMessageChunk):
                    # BaseChatModel's non-streaming fallback yields a complete message.
                    if isinstance(chunk, AIMessage):
                        if callback is not None:
                            for call in chunk.tool_calls:
                                if call["name"] == "submit_answer" and isinstance(
                                    call["args"].get("answer"), str
                                ):
                                    callback(call["args"]["answer"])
                        return chunk
                    continue
                total = chunk if total is None else total + chunk
                if thinking is not None and (thought := _thinking_text(chunk)):
                    thinking(thought)
                if callback is None:
                    continue
                text = chunk.text
                if text:
                    if wrapped:
                        if delta := parser.feed(text):
                            callback(delta)
                    elif self.on_body_delta is not None:
                        self.on_body_delta(text)
                if not wrapped:
                    for part in chunk.tool_call_chunks:
                        state = tools.setdefault(part["index"] or 0, dict(name="", args="", parser=None))
                        state["name"] += part.get("name") or ""
                        state["args"] += part.get("args") or ""
                        if state["name"] == "submit_answer":
                            if state["parser"] is None:
                                state["parser"] = AnswerDelta()
                                delta = cast(AnswerDelta, state["parser"]).feed(state["args"])
                            else:
                                delta = cast(AnswerDelta, state["parser"]).feed(part.get("args") or "")
                            if delta:
                                callback(delta)
        except Exception as exc:
            code = http_status(exc)
            if isinstance(exc, NotImplementedError) or (
                code in {400, 422, 501} and "stream" in str(exc).lower()
            ):
                if total is not None and callback is not None:
                    callback("")
                self._stream_disabled = True
                raise _StreamingUnsupported() from None
            raise
        if total is None:
            raise InvalidResponse("empty_stream")
        # LangChain's partial JSON parser repairs unfinished strings. A severed stream
        # must take the normal validation retry path instead of accepting that repair.
        for state in tools.values():
            if state["args"].strip():
                try:
                    json.loads(state["args"])
                except ValueError:
                    raise InvalidResponse("incomplete_tool_stream") from None
        return message_chunk_to_message(total)
