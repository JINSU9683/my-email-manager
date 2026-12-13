"""메인의 제출·한도·검증 경로를 코드로 강제하는 StateGraph."""

import hashlib
import re
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import Future
from concurrent.futures import TimeoutError as FutureTimeout
from concurrent.futures import wait as wait_futures
from contextlib import AbstractContextManager, contextmanager
from contextvars import ContextVar, copy_context
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from functools import partial
from threading import Lock, Thread
from time import monotonic
from traceback import format_exception
from typing import Any, Literal, TypedDict

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langgraph.graph import END, START, StateGraph

from mailmgr.core.llm.defaults import package_prompt
from mailmgr.core.llm.gateway import CONTEXT_MARGIN_TOKENS, ContextOverflow
from mailmgr.core.llm.tools import ToolCall, ToolSpec, history_message
from mailmgr.features.qa.compact import (
    Compaction,
    ContextFull,
    Measurement,
    NativeRequest,
    NativeStyle,
    compact_messages,
    default_native_style,
    estimate,
    measure,
    message_chars,
    native_instruction,
    threshold,
    trim_messages,
)
from mailmgr.features.qa.coverage import (
    COVERAGE_MIN_S,
    MAX_LISTED,
    PART_CHARS,
    coverage_correction,
    list_correction,
    plan_correction,
    previous_submission,
    uncovered_parts,
)
from mailmgr.features.qa.domain.answer import (
    Answer,
    Draft,
    Unit,
    annotate,
    answer_units,
    compose,
    compose_unsourced,
    kept_markdown,
    parse_draft,
)
from mailmgr.features.qa.domain.attribution import MAX_MAIL_CHARS, MAX_SEEN_MAILS, MailSource, attribute
from mailmgr.features.qa.domain.commands import NO_TARGET, parse_command, unknown_command_text
from mailmgr.features.qa.domain.context import Turn, history_text
from mailmgr.features.qa.domain.ledger import Ledger
from mailmgr.features.qa.domain.limits import Budget
from mailmgr.features.qa.domain.route import CONTINUE, INTERACTIVE, MAIL, RouteKind
from mailmgr.features.qa.events import span_scope, trace_span
from mailmgr.features.qa.explore import DATA_BANNER, row_header
from mailmgr.features.qa.failure import model_code
from mailmgr.features.qa.ports import (
    DEFAULT_RATIO,
    AttemptUsage,
    ContextConfig,
    Deps,
    MainContext,
    QaLlm,
    TokenUsage,
    graph_main_request,
    usage_sink,
)
from mailmgr.features.qa.route import ActiveTask, Route, classify, previous_question
from mailmgr.features.qa.settings import EvidenceMode
from mailmgr.features.qa.skills import (
    SKILL_BANNER,
    SKILL_MESSAGE_KEY,
    Skill,
    model_skills,
    skill_catalog,
    skill_result,
)
from mailmgr.features.qa.tools import (
    MAIN_TOOLS,
    SUBAGENT_TOOLS,
    SUBMIT,
    TOOL_RESULT_CHARS,
    Executor,
    batch_call_id,
    bounded,
    text_call,
    validate_call,
)
from mailmgr.features.qa.transcript import (
    DEFAULT_FORMAT,
    FORMAT_KEY,
    REDACTED,
    SKILL_KEY,
    model_messages,
    prompt_date,
)
from mailmgr.features.qa.verify import VerificationKey, verification_key, verify
from mailmgr.features.qa.versions import file_header

EVIDENCE_TOOLS = frozenset(
    spec.name for spec in MAIN_TOOLS if spec.name not in {"plan", "calculate", "submit_answer"}
)
FORCED_SEARCH_NOTICE = (
    "근거를 찾지 않고 답을 냈습니다. 아래는 질문 글로 찾은 근거입니다. "
    "근거를 읽고 답에 근거 번호를 붙여 submit_answer로 다시 내세요. "
    "더 필요하면 도구를 부르세요. 정말 메일에 없으면 다시 모른다고 내도 됩니다."
)
# 답을 조립할 때 아직 끝나지 않은 질문 분류를 기다리는 최대 시간.
ROUTE_SETTLE_S = 5.0
VERIFY_REASON = "인용한 근거만으로 이 문장 전체가 받쳐지지 않았습니다"
VERIFY_GUIDANCE = (
    "문장마다 그 내용이 실린 근거 번호를 모두 붙이세요(같은 메일의 다른 근거 번호도 됩니다). "
    "근거가 모자라면 더 찾고, 찾을 수 없는 부분은 빼거나 not_found에 넣어 submit_answer로 다시 내세요."
)


@dataclass(frozen=True)
class RunResult:
    answer: Answer
    ledger: Ledger
    process: dict[str, Any]
    main_calls: int
    llm_calls: int
    research_count: int
    # 러너가 채운다: 이 실행이 쓴 모델 토큰 누적(실패한 시도 포함).
    tokens: TokenUsage = field(default_factory=TokenUsage)


_AttributionLayer = Literal["ledger", "mail"]


@dataclass(frozen=True)
class _Verified:
    draft: Draft
    keep: tuple[int, ...]
    not_found: tuple[str, ...]
    numbers: frozenset[int]
    # 질문 분류가 받는 근거 없는 답(근거 확인 없이 그대로 조립한다).
    unsourced: RouteKind | None = None
    attributed: Mapping[int, _AttributionLayer] = field(default_factory=dict)


class _State(TypedDict):
    messages: list[BaseMessage]
    pending: tuple[ToolCall, ...]
    draft: Draft | None
    draft_text: str
    not_found: tuple[str, ...]
    attributed: tuple[tuple[int, _AttributionLayer], ...]
    attribute_step: int | None
    # 이번 턴에 답 점검을 했는지. 되돌림은 한 턴에 한 번이다.
    checked: bool
    # 이번 질문에서 하위 질문 목록 확인(규칙 12)을 했는지. 한 번이다.
    plan_checked: bool
    # 이번 턴에 목록 대조(잘린 목록 인용)를 했는지. 한 번이다(2026-12-14).
    list_checked: bool
    forced_search_attempted: bool
    # 질문 분류로 받은 근거 없는 답이면 그 종류(2026-12-02).
    unsourced: RouteKind | None
    final: bool
    retry_from: _Verified | None
    verified: _Verified | None
    submit_id: str | None
    result: RunResult | None


def _without_images(message: dict[str, Any]) -> dict[str, Any]:
    """상세 기록에 이미지 바이트(base64)를 쓰지 않는다. 이미지 자리만 남긴다."""
    content = message.get("content")
    if isinstance(content, list):
        message["content"] = [
            {"type": "image_url", "image_url": {"url": "(이미지 생략)"}}
            if isinstance(part, dict) and part.get("type") == "image_url"
            else part
            for part in content
        ]
    return message


THINKING_FLUSH_SECONDS = 0.3
THINKING_FLUSH_CHARS = 400
tool_call_id: ContextVar[str | None] = ContextVar("qa_tool_call_id", default=None)


@contextmanager
def _tool_scope(call_id: str) -> Iterator[None]:
    token = tool_call_id.set(call_id)
    try:
        with span_scope(f"t:{call_id}"):
            yield
    finally:
        tool_call_id.reset(token)


def current_parent() -> str:
    """상세 기록의 parent: 지금 단계·도구·제출 뒤 처리 span, 동시 실행 묶음이면 그 도구, 없으면 턴."""
    if (span := trace_span.get()) is not None:
        return span
    if (call_id := batch_call_id.get()) is not None:
        return f"t:{call_id}"
    return "turn"


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


class _ThinkingStream:
    """토큰 단위로 오는 생각 조각을 묶어 사건 하나로 낸다. 사건 500개 상한을 생각 글이 다 쓰지 않게 한다."""

    def __init__(self, emit: Callable[[str], None], clock: Callable[[], float] = monotonic) -> None:
        self.emit, self.clock = emit, clock
        self.pending: list[str] = []
        self.size, self.since = 0, 0.0

    def feed(self, text: str) -> None:
        if not self.pending:
            self.since = self.clock()
        self.pending.append(text)
        self.size += len(text)
        if self.size >= THINKING_FLUSH_CHARS or self.clock() - self.since >= THINKING_FLUSH_SECONDS:
            self.flush()

    def flush(self) -> None:
        if self.pending:
            self.emit("".join(self.pending))
        self.pending.clear()
        self.size = 0


class ObservedLlm:
    """서브 에이전트 호출까지 센다. 내용 기록은 옵트인 콜백에만 전달한다."""

    def __init__(
        self,
        llm: QaLlm,
        trace: Callable[[dict[str, Any]], None],
        event: Callable[[dict[str, Any]], None] | None = None,
        progress: Callable[[str], None] = lambda _: None,
        *,
        observe_context: Callable[[MainContext], None] = lambda _: None,
        auto_compact_pct: int = 100,
    ) -> None:
        self.llm, self.trace, self.calls = llm, trace, 0
        self.event, self.progress, self.main_calls = event, progress, 0
        self.observe_context = observe_context
        self.auto_compact_pct = auto_compact_pct
        self.stage_calls: dict[str, int] = {}
        # 상세 기록: 도구 호출 id → 그 호출을 낸 모델 호출 span.
        self.tool_parents: dict[str, str] = {}
        self.last_main_span = "turn"
        self._tool_usage: dict[str, TokenUsage] = {}
        self._calls_lock = Lock()
        self._worker_llm: ContextVar[QaLlm | None] = ContextVar("qa_worker_llm", default=None)

    @contextmanager
    def worker_scope(self, scope: Callable[[], AbstractContextManager[Deps]]) -> Iterator[Deps]:
        with scope() as deps:
            token = self._worker_llm.set(deps.llm)
            try:
                yield replace(deps, llm=self, trace=self.trace)
            finally:
                self._worker_llm.reset(token)

    def input_chars(self, stage: str, *, body_only: bool = False, ratio: float | None = None) -> int:
        llm = self._worker_llm.get() or self.llm
        if ratio is not None:
            return llm.input_chars(stage, body_only=body_only, ratio=ratio)
        return llm.input_chars(stage, body_only=True) if body_only else llm.input_chars(stage)

    def context_config(self) -> ContextConfig:
        config = getattr(self.llm, "context_config", None)
        return config() if config is not None else ContextConfig("", 0, 0)

    def usage(self) -> TokenUsage:
        return (self._worker_llm.get() or self.llm).usage()

    def main_request_overhead(self, tools: Sequence[ToolSpec], *, has_addendum: bool) -> tuple[int, int]:
        return self.llm.main_request_overhead(tools, has_addendum=has_addendum)

    def take_tool_usage(self, call_id: str) -> TokenUsage:
        with self._calls_lock:
            return self._tool_usage.pop(call_id, TokenUsage())

    def _model_end(
        self,
        stage: str,
        call: int,
        status: str,
        attempts: Sequence[AttemptUsage],
        main_request: tuple[int, int] | None,
    ) -> None:
        context = None
        cutoff = 0
        last = (
            next((a for a in reversed(attempts) if a.tokens.input > 0), None)
            if main_request is not None
            else None
        )
        if main_request is not None and last is not None and last.context_limit > 0:
            sent_chars, max_tokens = main_request
            context = MainContext(last.tokens.input, last.context_limit, sent_chars)
            cutoff = threshold(context.limit, max_tokens, self.auto_compact_pct)
        with self._calls_lock:
            if attempts and (call_id := tool_call_id.get() or batch_call_id.get()) is not None:
                total = self._tool_usage.get(call_id, TokenUsage())
                for attempt in attempts:
                    total += attempt.tokens
                self._tool_usage[call_id] = total
            if self.event is not None:
                self.event(dict(type="model_end", stage=stage, call=call, status=status))
                if context is not None:
                    self.event(
                        dict(
                            type="context",
                            tokens=context.tokens,
                            limit=context.limit,
                            threshold=cutoff,
                            estimated=False,
                        )
                    )
                self.event(dict(type="tokens", **self.llm.usage().as_dict()))
        if context is not None:
            self.observe_context(context)

    def call(self, stage: str, messages: Sequence[BaseMessage], **kwargs: Any) -> Any:
        # 메인 모델에 출력 상한을 덮어써 부르면 대화 요약 호출이다(Claude Code 방식 압축).
        # 메인 호출 수·초안·생각 흐름·문맥 측정에 넣지 않는다.
        main = stage == "qa_main" and kwargs.get("max_tokens") is None
        compacting = stage == "qa_compact" or (stage == "qa_main" and not main)
        with self._calls_lock:
            self.calls += 1
            self.stage_calls[stage] = self.stage_calls.get(stage, 0) + 1
            call = self.calls
            if main:
                self.main_calls += 1
            attempt = self.main_calls
        event = self.event
        thoughts: _ThinkingStream | None = None
        span, parent = f"m{call}", current_parent()
        started_at = _utc_now()
        started = monotonic()
        thinking: list[str] = []
        self.trace(
            dict(kind="model", phase="start", span=span, parent=parent, stage=stage, started_at=started_at)
        )
        if event is not None:
            if compacting:
                self.progress("compact")
            event(dict(type="model_start", stage=stage, call=call))
            if main:
                stream = thoughts = _ThinkingStream(
                    lambda text: event(dict(type="thinking_delta", call=call, attempt=attempt, text=text))
                )

                def think(text: str) -> None:
                    thinking.append(text)
                    stream.feed(text)

                kwargs["on_thinking"] = think

                def delta(text: str, kind: str = "draft_delta") -> None:
                    # 재시도의 빈 조각은 본문과 제출 답을 함께 초기화한다.
                    stream.flush()
                    event(
                        dict(
                            type=kind,
                            call=call,
                            attempt=attempt,
                            text=text,
                            **({"reset": True} if text == "" else {}),
                        )
                    )

                kwargs["on_delta"] = delta
                kwargs["on_body_delta"] = lambda text: delta(text, "assistant_delta")
        tools = kwargs.get("tools") or ()
        details: dict[str, Any] = dict(
            kind="model",
            phase="end",
            span=span,
            parent=parent,
            stage=stage,
            started_at=started_at,
            input=dict(
                messages=[_without_images(m.model_dump()) for m in messages],
                tools=[t.native() for t in tools],
                max_tokens=kwargs.get("max_tokens"),
            ),
        )

        def finished() -> dict[str, Any]:
            first = next((a.detail for a in attempts if a.detail), {})
            return dict(
                ended_at=_utc_now(),
                seconds=round(monotonic() - started, 3),
                endpoint=first.get("endpoint"),
                model=first.get("model"),
                attempts=[a.detail for a in attempts if a.detail],
            )

        attempts: list[AttemptUsage] = []
        main_request = None
        status = "failed"
        try:
            if main:
                # 실행 중 설정을 바꿔도 끝난 호출의 글자 수와 출력 한도는 호출 전 설정을 따른다.
                overhead, max_tokens = self.main_request_overhead(
                    tools,
                    has_addendum=bool(
                        messages and isinstance(messages[0], SystemMessage) and messages[0].text
                    ),
                )
                main_request = overhead + sum(map(message_chars, messages)), max_tokens
            token = usage_sink.set(attempts)
            try:
                result = (self._worker_llm.get() or self.llm).call(stage, messages, **kwargs)
            finally:
                usage_sink.reset(token)
        except Exception as error:
            stopped = isinstance(error, InterruptedError)
            code, cause, http = model_code(error)
            self.trace(
                dict(
                    **details,
                    **finished(),
                    status="stopped" if stopped else "failed",
                    output=dict(thinking="".join(thinking)) if thinking else None,
                    error=dict(
                        code=None if stopped else code,
                        cause=cause,
                        http_status=http,
                        exception=type(error).__name__,
                        message=str(error)[:2000],
                    ),
                    _exception=error,
                )
            )
            raise
        else:
            status = result.status
            calls = [dict(id=c.id, name=c.name, args=c.args) for c in result.tool_calls]
            with self._calls_lock:
                for item in result.tool_calls:
                    self.tool_parents[item.id] = span
                if main:
                    self.last_main_span = span
            self.trace(
                dict(
                    **details,
                    **finished(),
                    status=status,
                    output=dict(
                        text=result.text,
                        thinking="".join(thinking) or None,
                        tool_calls=calls,
                        rejected=list(result.rejected) or None,
                    ),
                    raw=_without_images(result.message.model_dump()) if result.message is not None else None,
                )
            )
        finally:
            if thoughts is not None:
                thoughts.flush()
            self._model_end(stage, call, status, attempts, main_request)
        if event is not None and compacting:
            self.progress("prepare")
        # 메인이 표준 도구 호출과 함께 쓴 글. JSON·CLI 방식의 글은 호출 그 자체이고,
        # 도구 호출 없는 글은 초안(draft)으로 나가므로 여기서 내지 않는다.
        if (
            event is not None
            and main
            and result.tool_calls
            and not any(c.name == "submit_answer" for c in result.tool_calls)
            and result.message is not None
            and (text := result.text.strip())
        ):
            event(dict(type="assistant_text", call=call, attempt=attempt, text=text))
        return result


def unsourced_paragraph(unsourced: Sequence[str], numbers: Sequence[int]) -> str:
    """되돌려 보낼 때 번호가 없는 문장과 쓸 수 있는 번호를 알려 준다.

    작은 모델은 "출처 없는 단위가 있다"는 일반 안내만으로는 고치지 못한다.
    """
    quoted = "\n".join(f"- {text[:120]}" for text in unsourced[:5])
    available = ", ".join(f"[{n}]" for n in numbers) or "없음"
    return (
        "아래 문장 끝에 근거 번호가 없어 답변에 넣을 수 없습니다.\n"
        f"{quoted}\n"
        f"지금까지 받은 근거 번호: {available}\n"
        "그 문장을 뒷받침하는 근거 번호를 문장 끝에 붙이세요(예: 납품일은 11월 20일입니다 [1])."
    )


_NOT_FOUND_PLACEHOLDERS = frozenset({"not_found", "none", "null", "n/a", "없음"})


def _real_not_found(values: Sequence[str]) -> tuple[str, ...]:
    """모델이 not_found 칸에 넣은 자리표시 값(`not_found`·`None`·빈 글자)은 화면에 보이지 않게 뺀다."""
    return tuple(
        text
        for value in values
        if (text := str(value).strip()) and text.casefold() not in _NOT_FOUND_PLACEHOLDERS
    )


def _evidence_correction(
    removed: Sequence[Unit],
    missing: Sequence[str],
    answer: str,
    not_found: Sequence[str],
    unsourced: Sequence[str] = (),
    numbers: Sequence[int] = (),
) -> str:
    lines = [unsourced_paragraph(unsourced, numbers)] if unsourced else []
    if removed:
        lines.append("근거 확인에서 아래 단위를 뺐습니다.")
        for unit in removed:
            cited = ", ".join(f"[{n}]" for n in unit.evidence)
            lines.append(f"- {unit.text[:PART_CHARS]} ({cited}): {VERIFY_REASON}")
    if missing:
        lines.append("질문에서 빠진 항목:")
        lines.extend(f"- {part[:PART_CHARS]}" for part in missing[:MAX_LISTED])
    lines.append(previous_submission(answer or "없음", not_found))
    lines.append(VERIFY_GUIDANCE)
    return "\n".join(lines)


def _after_agent(state: Mapping[str, Any]) -> str:
    if state.get("verified") is not None:
        return "compose"
    if state.get("draft") is not None:
        return "verify"
    return "finalize" if state.get("final") else "tools"


def _after_verify(state: Mapping[str, Any]) -> str:
    return "compose" if state.get("verified") is not None else "agent"


def main_addendum(deps: Deps, evidence_mode: EvidenceMode, parallel: bool) -> str:
    identity = deps.read.identity()
    profile = [f"사용자 이름: {identity.names}", f"내 주소: {identity.addresses}"]
    if affiliation := " · ".join(v for v in (identity.org, identity.dept, identity.title) if v):
        profile.append(f"내 소속: {affiliation}")
    if identity.work:
        profile.append(f"내 주요 업무: {identity.work}")
    return "\n\n".join(
        filter(
            None,
            (
                package_prompt("qa_main.direct").strip() if evidence_mode == "direct" else "",
                package_prompt("qa_main.parallel").strip() if parallel else "",
                "\n".join(profile),
                skill_catalog(model_skills(deps.skills)),
            ),
        )
    )


def build_graph(
    question: str,
    history: Sequence[Turn] = (),
    *,
    deps: Deps,
    budget: Budget,
    check_cancel: Callable[[], None],
    trace: Callable[[dict[str, Any]], None] = lambda _: None,
    node_progress: Callable[[str], None] = lambda _: None,
    event: Callable[[dict[str, Any]], None] | None = None,
    observe_ledger: Callable[[Ledger], None] = lambda _: None,
    observe_context: Callable[[MainContext], None] = lambda _: None,
    observe_measurement: Callable[[Measurement], None] = lambda _: None,
    summary: str = "",
    summary_upto_seq: int = 0,
    evidence_mode: EvidenceMode = "grader",
    parallel: bool = False,
    transcript: Sequence[BaseMessage] | None = None,
    ledger_state: dict[str, Any] | None = None,
    on_messages: Callable[[list[BaseMessage], list[list[int]]], None] = lambda *_: None,
    last_date: str | None = None,
    visible_mails: set[int] | None = None,
    start_number: int = 1,
    turn_id: int | None = None,
    measurement: Measurement | None = None,
    auto_compact: bool = True,
    auto_compact_pct: int = 100,
    skill_names: Sequence[str] = (),
    compaction_source: Callable[[], list[BaseMessage]] | None = None,
    on_compaction: Callable[[Compaction, list[BaseMessage]], None] = lambda *_: None,
    native_compact: NativeStyle | None = None,
    invoked_skill: Skill | None = None,
    mode_before: str | None = None,
    previous_answer: str = "",
) -> Any:
    style = native_compact or default_native_style()
    for previous in history:
        citations = previous.get("citations")
        if isinstance(citations, (list, tuple)):
            for citation in citations:
                if isinstance(citation, Mapping) and type(citation.get("number")) is int:
                    start_number = max(start_number, citation["number"] + 1)
    ledger = Ledger.load(ledger_state or {}, start_number=start_number)
    ledger.turn_id = turn_id
    if ledger_state:
        if visible_mails is None:
            visible_mails = {row.mail_id for row in deps.read.rows(sorted(ledger.mail_ids))}
        ledger.restrict(visible_mails)
    observe_ledger(ledger)
    batch_traces: dict[str, list[dict[str, Any]]] = {}
    trace_lock = Lock()

    def model_trace(entry: dict[str, Any]) -> None:
        if (call_id := batch_call_id.get()) is None:
            trace(entry)
        else:
            with trace_lock:
                batch_traces.setdefault(call_id, []).append(entry)

    measurement_size = 0
    measurement_model = ""
    measurement_overhead = 0

    def measured(context: MainContext) -> None:
        nonlocal measurement
        measurement = Measurement(
            context, measurement_size, measurement_model, overhead_chars=measurement_overhead
        )
        observe_context(context)
        observe_measurement(measurement)

    observed = ObservedLlm(
        deps.llm,
        model_trace if parallel else trace,
        event,
        node_progress,
        observe_context=measured,
        auto_compact_pct=auto_compact_pct,
    )
    emit = event or (lambda _: None)
    scope = partial(observed.worker_scope, deps.subagent_scope) if deps.subagent_scope is not None else None
    deps = replace(deps, llm=observed, subagent_scope=scope, trace=model_trace if parallel else trace)
    if parallel:
        executor = Executor(deps, ledger, budget, check_cancel, evidence_mode=evidence_mode, parallel=True)
    elif evidence_mode == "direct":
        executor = Executor(deps, ledger, budget, check_cancel, evidence_mode="direct")
    else:
        executor = Executor(deps, ledger, budget, check_cancel)
    search_summaries: dict[int, str | None] = {}
    search_responses: list[list[int]] = []
    read_skills = list(skill_names)
    format_for = getattr(observed.llm, "main_message_format", lambda: DEFAULT_FORMAT)
    message_format = format_for()
    prefix = f"turn-{turn_id or len(transcript or ())}-" if transcript else ""

    def append(
        messages: list[BaseMessage],
        message: BaseMessage,
        mails: Sequence[int] = (),
        *,
        skill: tuple[str, str] | None = None,
    ) -> None:
        metadata = {**message.response_metadata, FORMAT_KEY: message_format}
        if skill is not None:
            metadata[SKILL_KEY] = skill
            read_skills.append(skill[0])
        message = message.model_copy(update={"response_metadata": metadata})
        messages.append(message)
        on_messages([message], [sorted(set(mails))])

    def shown_mails(text: str) -> set[int]:
        return ledger.evidence_mails(int(n) for n in re.findall(r"\[(\d+)\]", text))

    def guard() -> None:
        check_cancel()
        if budget.time_left(final=True) <= 0:
            raise TimeoutError("timeout")

    def can_send_back(final: bool) -> bool:
        return not final and not budget.exhausted and budget.time_left() >= COVERAGE_MIN_S

    def mail_sources() -> list[MailSource]:
        sources = []
        for mail_id in ledger.seen_mails(MAX_SEEN_MAILS):
            guard()
            try:
                mail = deps.read.mail_text(mail_id)
            except (InterruptedError, TimeoutError):
                raise
            except Exception as error:
                trace(
                    dict(
                        kind="error",
                        span=trace_span.get() or "turn",
                        part="mail_body",
                        exception=type(error).__name__,
                        recovered=True,
                    )
                )
                continue
            if mail is None:
                continue
            header = row_header(mail.row)
            body = mail.body[:MAX_MAIL_CHARS]
            if body:
                sources.append(MailSource(mail_id, body, header))
            room = MAX_MAIL_CHARS - len(body)
            for file in mail.files:
                if room == 0:
                    break
                if file.kind != "attachment" or not file.has_text:
                    continue
                guard()
                try:
                    text = deps.read.file_text(mail_id, file.blob_hash)
                except (InterruptedError, TimeoutError):
                    raise
                except Exception as error:
                    trace(
                        dict(
                            kind="error",
                            span=trace_span.get() or "turn",
                            part="attachment_text",
                            exception=type(error).__name__,
                            recovered=True,
                        )
                    )
                    continue
                if text:
                    text = text[:room]
                    room -= len(text)
                    sources.append(
                        MailSource(
                            mail_id,
                            text,
                            {**header, **file_header(file.name, None)},
                            owner_kind="attachment",
                            part="attachment_text",
                            attachment_id=file.attachment_id,
                            blob_hash=file.blob_hash,
                        )
                    )
        return sources

    # 질문 분류(2026-12-02): 준비 때 작업 스레드에서 메인과 동시에 시작하고 필요할 때 결과를 기다린다.
    asked_before = previous_question(transcript or (), history)
    routing: dict[str, Any] = {}
    mode = invoked_skill.name if invoked_skill is not None and invoked_skill.mode == "interactive" else None
    continuing = (
        next(
            (skill for skill in deps.skills if skill.name == mode_before and skill.mode == "interactive"),
            None,
        )
        if invoked_skill is None and mode_before is not None
        else None
    )
    task = ActiveTask(continuing.description, previous_answer) if continuing is not None else None
    fallback = CONTINUE if task is not None else MAIL

    def start_route() -> None:
        scope = deps.subagent_scope
        if mode is not None or scope is None or "future" in routing:
            return
        future: Future[Route] = Future()
        routing["future"] = future

        def work() -> None:
            try:
                with scope() as worker:
                    route = classify(
                        question, asked_before, llm=worker.llm, time_left=budget.time_left(), task=task
                    )
            except BaseException:
                route = Route(fallback, "failed", 0.0)
            future.set_result(route)

        Thread(target=copy_context().run, args=(work,), name="qa-route", daemon=True).start()

    def accept_kind() -> RouteKind:
        nonlocal mode
        if invoked_skill is not None and mode is not None:
            return INTERACTIVE
        if "route" not in routing:
            future = routing.get("future")
            if future is None:
                left = budget.time_left()
                routing["route"] = classify(question, asked_before, llm=observed, time_left=left, task=task)
            else:
                while "route" not in routing:
                    guard()
                    try:
                        routing["route"] = future.result(timeout=0.2)
                    except FutureTimeout:
                        if budget.time_left() <= 0:
                            routing["route"] = Route(fallback, "failed", 0.0)
        route: Route = routing["route"]
        if task is not None and route.kind is not MAIL:
            mode = mode_before
        return route.kind

    def route_record() -> dict[str, Any]:
        route = routing.get("route")
        future = routing.get("future")
        if route is None and future is not None:
            # 분류는 보통 메인 첫 호출보다 먼저 끝난다. 남았으면 잠깐만 기다려 호출 수·토큰에 넣는다.
            # 답은 이미 정해졌으므로 시간 한도로 턴을 실패시키지 않고 중지 요청만 본다.
            waited = monotonic()
            while not future.done() and monotonic() - waited < ROUTE_SETTLE_S:
                check_cancel()
                wait_futures([future], timeout=0.2)
        if route is None and future is not None and future.done():
            route = future.result()
        return route.record() if route is not None else dict(status="pending" if future else "skipped")

    tool_started: dict[str, tuple[str, float]] = {}
    check_count = 0
    check_lock = Lock()

    def tool_start(call: ToolCall, forced: bool = False) -> None:
        emit(dict(type="tool_start", id=call.id, name=call.name, args=call.args, forced=forced))
        tool_started[call.id] = (_utc_now(), monotonic())
        trace(
            dict(
                kind="tool",
                phase="start",
                span=f"t:{call.id}",
                parent=observed.tool_parents.get(call.id, "turn"),
                name=call.name,
                args=call.args,
                forced=forced,
                started_at=tool_started[call.id][0],
            )
        )

    def tool_end(
        call: ToolCall, start: float, offset: int, status: str = "done", result: str | None = None
    ) -> None:
        steps = executor.steps[offset:]
        step = steps[-1] if steps else {}
        emit_tool_end(call, start, budget.elapsed, step, status, result)

    def tool_record(
        call: ToolCall,
        step: Mapping[str, object],
        status: str,
        result: str | None,
        numbers: Sequence[int] = (),
    ) -> None:
        started_at, started = tool_started.pop(call.id, (_utc_now(), monotonic()))
        repeated = bool(step.get("repeated"))
        trace(
            dict(
                kind="tool",
                phase="end",
                span=f"t:{call.id}",
                parent=observed.tool_parents.get(call.id, "turn"),
                name=call.name,
                args=call.args,
                forced=call.id == "forced-search",
                repeated=repeated,
                started_at=started_at,
                ended_at=_utc_now(),
                seconds=round(monotonic() - started, 3),
                status="repeated" if repeated and status == "done" else status,
                result=result,
                evidence=sorted({int(n) for n in re.findall(r"\[(\d+)\]", result or "")} | set(numbers)),
            )
        )

    @contextmanager
    def check_scope(name: str) -> Iterator[dict[str, Any]]:
        """제출 뒤 처리 하나(x:n)의 시작·끝 줄. 안에서 부른 모델 호출의 parent가 된다."""
        nonlocal check_count
        with check_lock:
            check_count += 1
            span = f"x:{check_count}"
        started_at, started = _utc_now(), monotonic()
        base = dict(kind="check", span=span, parent="turn", name=name, started_at=started_at)
        trace(dict(**base, phase="start"))
        info: dict[str, Any] = {}
        status = "failed"
        try:
            with span_scope(span):
                yield info
            status = info.pop("status", "done")
        except InterruptedError:
            status = "stopped"
            raise
        finally:
            trace(
                dict(
                    **base,
                    phase="end",
                    ended_at=_utc_now(),
                    seconds=round(monotonic() - started, 3),
                    status=status,
                    **info,
                )
            )

    def check_note(name: str, **info: Any) -> None:
        with check_scope(name) as values:
            values.update(info)

    def emit_tool_end(
        call: ToolCall,
        start: float,
        end: float,
        step: Mapping[str, object],
        status: str,
        result: str | None = None,
    ) -> None:
        tool_record(call, step, status, result)
        summary = {
            k: v
            for k, v in step.items()
            if type(v) in (int, float) and k not in {"seconds", "started_s", "ended_s"}
        }
        tokens = observed.take_tool_usage(call.id)
        emit(
            dict(
                type="tool_end",
                id=call.id,
                status=status,
                seconds=round(end - start, 3),
                repeated=bool(step.get("repeated")),
                summary=summary,
                **(
                    {"tokens": tokens.as_dict()}
                    if call.name in SUBAGENT_TOOLS and tokens != TokenUsage()
                    else {}
                ),
            )
        )

    def force_search() -> tuple[str, list[int]] | None:
        call = ToolCall("forced-search", "semantic_search", {"query": question[:2000]})
        start, offset = budget.elapsed, len(executor.steps)
        tool_start(call, True)
        status = "failed"
        marker = ledger.mark()
        text: str | None = None
        try:
            with _tool_scope(call.id):
                text = executor.execute(call, forced=True)
            guard()
            status = "done"
        except InterruptedError:
            raise
        except Exception as error:
            guard()
            trace(
                dict(
                    kind="error",
                    span=f"t:{call.id}",
                    exception=type(error).__name__,
                    message=str(error)[:2000],
                    recovered=True,
                )
            )
            return None
        finally:
            tool_end(call, start, offset, status, text)
        found = text or ""
        return found, ledger.mails_since(marker, (int(n) for n in re.findall(r"\[(\d+)\]", found)))

    def check_coverage(answer: str, not_found: tuple[str, ...], *, after_verify: bool = False) -> list[str]:
        started = budget.elapsed
        with check_scope("coverage") as info:
            missing = uncovered_parts(
                question,
                answer,
                not_found,
                llm=observed,
                budget=budget,
                check_cancel=guard,
                plan=[text for text, _ in executor.plan],
            )
            sent_back = bool(missing) and (not after_verify or can_send_back(False))
            info.update(
                outcome="skipped" if missing is None else "checked", missing=missing, sent_back=sent_back
            )
        executor.steps.append(
            dict(
                tool="check_coverage",
                uncovered=None if missing is None else len(missing),
                sent_back=sent_back,
                seconds=round(budget.elapsed - started, 3),
            )
        )
        return missing if sent_back and missing else []

    def prepare(state: _State) -> dict[str, Any]:
        guard()
        start_route()
        messages = list(transcript or ())
        today = deps.now().date().isoformat()
        previous_date = last_date or next(
            (date for m in reversed(messages) if (date := prompt_date(m))), None
        )
        context = (f"오늘: {today}\n" if today != previous_date else "") + f"새 질문: {question}"

        def append_question() -> None:
            if invoked_skill is not None:
                name = invoked_skill.name
                append(
                    messages,
                    HumanMessage(skill_result(invoked_skill, TOOL_RESULT_CHARS)),
                    skill=(name, hashlib.sha256(invoked_skill.body.encode()).hexdigest()),
                )
                executor.steps.append(dict(tool="invoke_skill", name=name, status="ok"))
                if invoked_skill.invocation == "auto":
                    executor.mark_read_skill(name)
            append(messages, HumanMessage(context))

        if messages or not history:
            append_question()
            return {"messages": messages}
        previous_turns: list[Turn] = []
        refs: set[int] = set()
        for turn in history:
            mail_ids = turn.get("mail_ids", ())
            if isinstance(mail_ids, (list, tuple)):
                refs.update(mid for mid in mail_ids if type(mid) is int)
            citations = turn.get("citations", ())
            if not isinstance(citations, (list, tuple)):
                citations = ()
            descriptors = []
            for citation in citations:
                if not isinstance(citation, Mapping):
                    continue
                descriptor = dict(citation)
                mid = descriptor.get("mail_id")
                if type(mid) is int:
                    refs.add(mid)
                cited_mails = descriptor.get("mail_ids", ())
                if isinstance(cited_mails, (list, tuple)):
                    refs.update(mid for mid in cited_mails if type(mid) is int)
                rows = deps.read.rows([mid]) if type(mid) is int else []
                if rows:
                    descriptor["header"] = row_header(rows[0])
                descriptors.append(descriptor)
            previous_turns.append({**turn, "citations": descriptors})
        blocked = refs - {row.mail_id for row in deps.read.rows(sorted(refs))}
        previous = history_text(previous_turns, summary=summary, summary_upto_seq=summary_upto_seq)
        if previous:
            append(messages, HumanMessage("이전 대화(도구 기록 없음)\n" + previous), sorted(refs))
            if blocked:
                messages[-1] = HumanMessage(REDACTED)
        append_question()
        return {"messages": messages}

    def response(state: _State, *, final: bool) -> dict[str, Any]:
        nonlocal message_format, measurement, measurement_size, measurement_model
        guard()
        message_format = format_for()
        raw = list(state["messages"])
        profile = main_addendum(deps, evidence_mode, parallel)
        retry_from = state.get("retry_from")
        attempt = observed.main_calls + 1

        def draft_event(text: str, outcome: str, **detail: Any) -> None:
            # detail은 되돌림 사유의 숫자·항목만 담는다(unsourced_count, missing).
            emit(
                dict(
                    type="draft",
                    attempt=attempt,
                    text=text if isinstance(text, str) else "",
                    outcome=outcome,
                    **detail,
                )
            )

        specs = (SUBMIT,) if final else executor.specs
        reserve, _ = observed.main_request_overhead(specs, has_addendum=bool(profile))
        reserve += len(profile)
        config = observed.context_config()
        if measurement is not None and measurement.model != config.model:
            measurement = None
        cutoff = threshold(config.limit, config.max_tokens, auto_compact_pct)
        capacity = threshold(config.limit, config.max_tokens, 100)
        legacy_room = deps.llm.input_chars("qa_main") - reserve if not config.limit else 0

        def sending_copy() -> list[BaseMessage]:
            messages = list(raw)
            for indices in search_responses[:-2]:
                for index in indices:
                    if short := search_summaries[index]:
                        messages[index] = messages[index].model_copy(update={"content": short})
            return messages

        def estimate_now() -> tuple[int, float | None]:
            size = sum(map(message_chars, sending_copy()))
            tokens, _, ratio = measure(config.model, measurement, size, reserve)
            return tokens, ratio

        def announce() -> None:
            if config.limit:
                emit(
                    dict(
                        type="context",
                        tokens=estimate_now()[0],
                        limit=config.limit,
                        threshold=cutoff,
                        estimated=True,
                    )
                )

        def compress(trigger: str) -> bool:
            nonlocal measurement
            before, ratio = estimate_now()
            emit(dict(type="compact_start", trigger=trigger, before=before, after=None, status="running"))
            try:
                source = compaction_source() if compaction_source is not None else raw
                # A: 직전 메인 호출과 같은 시스템·도구·메시지 사본 끝에 요약 지시 하나(공급사 캐시가 맞는다).
                copy = source if compaction_source is not None else sending_copy()
                needed = (
                    measure(config.model, measurement, sum(map(message_chars, copy)), reserve)[0]
                    + round(len(native_instruction(style, ratio=ratio)) * (ratio or DEFAULT_RATIO))
                    + style.max_tokens
                )
                native = NativeRequest(
                    [SystemMessage(profile), *model_messages(copy, message_format)],
                    specs,
                    style,
                    fits=not config.limit or needed <= config.limit - CONTEXT_MARGIN_TOKENS,
                )
                started, used = monotonic(), observed.usage()
                with check_scope("compact") as info:
                    info.update(trigger=trigger, before=before)
                    compacted = compact_messages(
                        source,
                        llm=observed,
                        budget=budget,
                        check_cancel=guard,
                        today=deps.now().date().isoformat(),
                        skills=deps.skills,
                        names=read_skills,
                        ratio=ratio,
                        native=native,
                    )
                summary, replacement = compacted.summary, compacted.messages
            except InterruptedError:
                emit(dict(type="compact_end", trigger=trigger, before=before, after=None, status="stopped"))
                raise
            except Exception:
                guard()
                emit(dict(type="compact_end", trigger=trigger, before=before, after=None, status="failed"))
                emit(dict(type="notice", code="compact_failed"))
                executor.notices.append("compact_failed")
                return False
            if observed.main_calls:
                replacement.append(HumanMessage(f"새 질문: {question}"))
            if final:
                replacement.append(limit_message)
            replacement = [
                m.model_copy(
                    update={"response_metadata": {**m.response_metadata, FORMAT_KEY: message_format}}
                )
                for m in replacement
            ]
            after = estimate(None, sum(map(message_chars, replacement)) + reserve, ratio)
            try:
                on_compaction(
                    Compaction(
                        trigger,
                        "",
                        summary,
                        before,
                        after,
                        compacted.method,
                        compacted.reason,
                        compacted.truncated,
                        monotonic() - started,
                        observed.usage() - used,
                    ),
                    replacement,
                )
            except InterruptedError:
                emit(dict(type="compact_end", trigger=trigger, before=before, after=None, status="stopped"))
                raise
            except Exception:
                emit(dict(type="compact_end", trigger=trigger, before=before, after=None, status="failed"))
                raise
            if measurement is not None:
                measurement = replace(measurement, valid=False)
            raw[:] = replacement
            executor.keep_read_skills(
                m.response_metadata[SKILL_MESSAGE_KEY]
                for m in replacement
                if SKILL_MESSAGE_KEY in m.response_metadata and m.text.startswith(SKILL_BANNER)
            )
            search_summaries.clear()
            search_responses.clear()
            emit(
                dict(
                    type="compact_end",
                    trigger=trigger,
                    before=before,
                    after=after,
                    status="done",
                    method=compacted.method,
                    truncated=compacted.truncated,
                )
            )
            announce()
            return True

        def send(safety_room: int | None = None) -> Any:
            nonlocal measurement_size, measurement_model, measurement_overhead
            guard()
            messages = sending_copy()
            size = sum(map(message_chars, messages))
            tokens, _, ratio = measure(config.model, measurement, size, reserve)
            if config.limit:
                available = size + int((capacity - tokens) / (ratio or DEFAULT_RATIO))
            else:
                available = legacy_room
            if safety_room is not None:
                available = min(available, safety_room)
            if sum(map(message_chars, messages)) > available:
                messages = trim_messages(messages, available)
            if sum(map(message_chars, messages)) > available:
                for index, short in search_summaries.items():
                    if short and isinstance(messages[index], HumanMessage):
                        messages[index] = messages[index].model_copy(update={"content": short})
            if sum(map(message_chars, messages)) > available:
                raise ContextFull("context_full")
            measurement_size = sum(map(message_chars, messages))
            measurement_model = config.model
            measurement_overhead = reserve
            sent = [SystemMessage(profile), *model_messages(messages, message_format)]
            token = graph_main_request.set(bool(config.limit))
            try:
                return deps.llm.call("qa_main", sent, tools=specs, time_left=budget.time_left(final=final))
            finally:
                graph_main_request.reset(token)

        limit_message = HumanMessage(
            "실행 한도에 도달했습니다. 지금까지의 근거로 submit_answer만 호출하세요. "
            "근거가 없으면 빈 답을 제출하세요."
        )
        if final:
            append(raw, limit_message)
        announce()
        if auto_compact and config.limit:
            for _ in range(5):
                if estimate_now()[0] < cutoff or not compress("auto"):
                    break
        try:
            try:
                result = send()
            except ContextOverflow as exc:
                compacted = auto_compact and compress("overflow")
                if not compacted and exc.retry_chars is None:
                    raise ContextFull("context_full") from None
                try:
                    result = send(None if compacted else exc.retry_chars)
                except ContextOverflow:
                    raise ContextFull("context_full") from None
        except ContextFull:
            if config.limit:
                raise
            if retry_from is not None:
                return {"verified": retry_from}
            draft_event("", "final")
            return {"final": True, "pending": (), "draft": parse_draft("", known=ledger.numbers)}
        except InterruptedError:
            raise
        except Exception as exc:
            if retry_from is not None:
                guard()
                return {"verified": retry_from}
            if isinstance(exc, TimeoutError):
                guard()
                if budget.time_left() <= 0 and not final:
                    return {"final": final, "pending": (), "messages": raw}
            raise
        pending = result.tool_calls if result.status == "done" else ()
        # 게이트웨이가 받지 않은 도구 호출(없는 도구·깨진 형식)의 이유.
        # 있으면 글 답·글로 쓴 호출로 보지 않는다.
        rejected = result.rejected if result.status == "done" else ()
        if result.status == "done" and not pending and not rejected:
            # 로컬 모델이 도구 호출을 글로 쓴 경우: 인자 검사를 통과하는 한 개만 호출로 받는다.
            written = text_call(result.text, (s.name for s in specs))
            pending = (written,) if written else ()
        pending = tuple(
            replace(call, id=f"{prefix}main-{budget.calls}-{i}") for i, call in enumerate(pending[:3])
        )
        # 상세 기록: 이름을 바꾼 도구 호출의 parent는 방금 끝난 메인 호출이다.
        for call in pending:
            observed.tool_parents[call.id] = observed.last_main_span
        if pending:
            ai = history_message(result.message if result.tool_calls else None, pending)
            if not result.tool_calls and result.text:
                ai = ai.model_copy(update={"content": result.text})
            append(raw, ai)
        elif isinstance(result.message, AIMessage):
            append(raw, history_message(result.message, ()))
        elif result.text:
            append(raw, AIMessage(result.text))
        guard()
        # 글로 낸 답(규칙 3 완화, 2026-12-02): 장부의 근거 번호를 인용했거나, 근거 번호가 없고
        # 질문 분류가 근거 없는 답을 받는 종류면 not_found 없는 제출로 받는다.
        # 대응하는 도구 호출이 없어 id는 비운다.
        written_answer: ToolCall | None = None
        if result.status == "done" and not pending and not rejected and result.text.strip():
            if task is not None:
                accept_kind()
            cited = bool(parse_draft(result.text, known=ledger.numbers).units)
            if mode is not None or cited or (not final and retry_from is None and accept_kind().unsourced_ok):
                written_answer = ToolCall("", "submit_answer", {"answer": result.text, "not_found": []})

        def feedback(text: str, mails: Sequence[int] = (), *, check: str | None = None) -> None:
            if check is not None:
                check_note(check, outcome="sent_back", sent_back=True, message=text)
            for call in pending:
                append(
                    raw, ToolMessage("호출을 받아들이지 않았습니다.", tool_call_id=call.id, name=call.name)
                )
            append(raw, HumanMessage(text), mails)

        names = [c.name for c in pending]
        if len(names) > 1 and names.count("submit_answer") == 1 and set(names) == {"plan", "submit_answer"}:
            # 규칙 3의 예외(후보 9b): 같은 응답의 plan을 먼저 실행해 목록을 고친 뒤 제출로 받는다.
            # 답 직전 목록 고치기가 따로 메인 호출 한 번이 되지 않게 한다.
            for call in pending:
                if call.name == "plan":
                    start, offset = budget.elapsed, len(executor.steps)
                    tool_start(call)
                    text = executor.execute(call)
                    tool_end(call, start, offset, result=text)
                    append(raw, ToolMessage(text, tool_call_id=call.id, name=call.name))
            pending = tuple(c for c in pending if c.name == "submit_answer")
        submitted = len(pending) == 1 and pending[0].name == "submit_answer"
        submission = pending[0] if submitted else written_answer
        accepted: Draft | None = None
        unsourced: RouteKind | None = None
        if submission is not None:
            try:
                validate_call(submission)
                draft = parse_draft(submission.args["answer"], known=ledger.numbers)
                if mode is not None or task is not None:
                    kind = accept_kind()
                    if mode is not None:
                        unsourced = kind
                        draft = parse_draft("", known=ledger.numbers)
                if unsourced is None and (
                    not draft.units
                    and (draft.unsourced or draft.dropped_lines)
                    and not final
                    and retry_from is None
                    and (kind := accept_kind()).unsourced_ok
                ):
                    # 메일 자료가 필요 없는 질문의 근거 없는 답: 규칙 4·11·12·5와 근거 확인을 하지 않는다.
                    unsourced = kind
                accepted = draft
            except (ValueError, TypeError):
                pass
        if accepted is not None and submission is not None and unsourced is not None:
            args = submission.args
            executor.steps.append(dict(tool="accept_unsourced", kind=unsourced.name, seconds=0))
            draft_event(args["answer"], "accepted")
            check_note("submit", outcome="accepted_unsourced", args=args)
            return {
                "draft": accepted,
                "draft_text": args["answer"],
                "not_found": () if mode is not None else _real_not_found(args["not_found"]),
                "messages": raw,
                "pending": (),
                "submit_id": submission.id or None,
                "final": final,
                "checked": True,
                "unsourced": unsourced,
            }
        if accepted is not None and submission is not None:
            args = submission.args
            not_found = _real_not_found(args["not_found"])
            attributed: list[tuple[int, _AttributionLayer]] = []
            attribute_step = None
            if accepted.unsourced or accepted.dropped_lines:
                started = budget.elapsed
                known = ledger.numbers
                with check_scope("attribution") as info:
                    attribution = attribute(accepted, ledger, mail_sources)
                    info.update(
                        sentences=len(accepted.unsourced),
                        ledger=attribution.ledger,
                        mail=attribution.mail,
                        unmatched=attribution.unmatched,
                    )
                guard()
                inserted: list[int] = []
                annotated = annotate(
                    args["answer"], accepted, attribution.cite, attribution.drop, inserted=inserted
                )
                sentences, structure = len(accepted.unsourced), accepted.dropped_lines
                accepted = parse_draft(annotated, known=ledger.numbers)
                for index, (start, end) in enumerate(accepted.unit_spans):
                    if any(start <= offset < end for offset in inserted):
                        layer: _AttributionLayer = (
                            "ledger" if known.issuperset(accepted.units[index].evidence) else "mail"
                        )
                        attributed.append((index, layer))
                attribute_step = len(executor.steps)
                executor.steps.append(
                    dict(
                        tool="attribute",
                        sentences=sentences,
                        structure=structure,
                        absence=attribution.absence,
                        ledger=attribution.ledger,
                        mail=attribution.mail,
                        unmatched=attribution.unmatched,
                        seconds=round(budget.elapsed - started, 3),
                    )
                )
            forced_search_attempted = state["forced_search_attempted"]
            if (
                retry_from is None
                and not forced_search_attempted
                # 설정 → 도구에서 semantic_search를 끄면 대신 찾기도 하지 않는다(2026-12-03).
                and any(spec.name == "semantic_search" for spec in executor.specs)
                and can_send_back(final)
                and not any(ledger.inherited_numbers.intersection(unit.evidence) for unit in accepted.units)
                and not any(
                    step["tool"] in EVIDENCE_TOOLS and not step.get("repeated") and not step.get("invalid")
                    for step in executor.steps
                )
            ):
                forced_search_attempted = True
                forced = force_search()
                if forced is not None:
                    evidence, mails = forced
                    draft_event(args["answer"], "forced_search")
                    previous = previous_submission(args["answer"], not_found)
                    feedback(f"{FORCED_SEARCH_NOTICE}\n{evidence}\n{previous}", mails, check="forced_search")
                    if evidence_mode == "direct":
                        index = len(raw) - 1
                        search_responses.append([index])
                        search_summaries[index] = (
                            f"{FORCED_SEARCH_NOTICE}\n{DATA_BANNER}\n{executor.search_summary}\n{previous}"
                            if executor.search_summary is not None
                            else None
                        )
                    return {
                        "messages": raw,
                        "pending": (),
                        "forced_search_attempted": True,
                    }
            # 규칙 12: 답 전에 plan을 불렀으면 끝나지 않은 항목이 남은 제출을 한 번 되돌린다(답 점검 전).
            plan_checked = state["plan_checked"]
            if executor.plan and retry_from is None and not plan_checked and can_send_back(final):
                plan_checked = True
                unfinished = [(n, text) for n, (text, done) in enumerate(executor.plan, 1) if not done]
                executor.steps.append(
                    dict(tool="check_plan", pending=len(unfinished), sent_back=bool(unfinished), seconds=0)
                )
                if unfinished:
                    draft_event(args["answer"], "plan", missing=[text for _, text in unfinished])
                    feedback(plan_correction(unfinished, args["answer"], not_found), check="plan")
                    return {
                        "messages": raw,
                        "pending": (),
                        "plan_checked": True,
                        "forced_search_attempted": forced_search_attempted,
                    }
            # 목록 대조: 잘린 목록에서 본 메일로 답하면 한 번 되돌린다(답 점검 전, 2026-12-14).
            list_checked = state["list_checked"]
            if retry_from is None and not list_checked and can_send_back(final):
                cut, short = executor.short_lists(
                    ledger.item_mails(int(n) for n in re.findall(r"\[(\d+)\]", args["answer"]))
                )
                if cut:
                    list_checked = True
                    executor.steps.append(
                        dict(
                            tool="check_coverage_list",
                            lists=cut,
                            short=len(short),
                            sent_back=bool(short),
                            seconds=0,
                        )
                    )
                if short:
                    lists = [(v.number, v.total, len(v.shown), v.next_offset) for v in short]
                    draft_event(
                        args["answer"],
                        "coverage_list",
                        missing=[f"조회 [{n}] 전체 {total}통 중 {seen}통" for n, total, seen, _ in lists],
                    )
                    feedback(list_correction(lists, args["answer"], not_found), check="coverage_list")
                    return {
                        "messages": raw,
                        "pending": (),
                        "list_checked": True,
                        "plan_checked": plan_checked,
                        "forced_search_attempted": forced_search_attempted,
                    }
            # 자동 검색이 실패한 경우에도 다시 낼 호출·시간을 확인한 뒤 점검한다.
            if retry_from is None and not state["checked"] and can_send_back(final):
                missing = check_coverage(args["answer"], not_found)
                if missing:
                    draft_event(args["answer"], "coverage", missing=list(missing))
                    feedback(coverage_correction(missing, args["answer"], not_found), check="coverage")
                    return {
                        "messages": raw,
                        "pending": (),
                        "checked": True,
                        "plan_checked": plan_checked,
                        "list_checked": list_checked,
                        "forced_search_attempted": forced_search_attempted,
                    }
            draft_event(args["answer"], "final" if final else "accepted")
            check_note("submit", outcome="accepted", args=args)
            return {
                "draft": accepted,
                "draft_text": args["answer"],
                "not_found": not_found,
                "messages": raw,
                "pending": (),
                "submit_id": submission.id or None,
                "final": final,
                "checked": True,
                "plan_checked": plan_checked,
                "list_checked": list_checked,
                "forced_search_attempted": forced_search_attempted,
                "attributed": tuple(attributed),
                "attribute_step": attribute_step,
            }
        if final:
            draft_event(result.text, "final")
            if pending:
                feedback("답변을 제출하지 못했습니다.", check="final")
            return {
                "final": True,
                "pending": (),
                "messages": raw,
                "draft": parse_draft("", known=ledger.numbers),
                "attributed": (),
                "attribute_step": None,
            }
        if rejected:
            feedback(
                f"도구 호출을 받아들이지 않았습니다: {'; '.join(rejected)}. 이유를 고쳐 다시 부르세요.",
                check="rejected_calls",
            )
            return {"messages": raw, "pending": (), **({"verified": retry_from} if retry_from else {})}
        if not pending or any(c.name == "submit_answer" for c in pending):
            draft_event(pending[0].args.get("answer", "") if submitted else result.text, "invalid")
            feedback(
                check="invalid",
                text="도구는 글로 쓰지 말고 도구 호출로 부르세요. "
                "근거가 더 필요하면 semantic_search 같은 도구를 호출하고, "
                "답은 submit_answer 도구의 단독 호출로 내세요. 도구 인자를 확인하세요.",
            )
            return {"messages": raw, "pending": (), **({"verified": retry_from} if retry_from else {})}
        return {"messages": raw, "pending": pending}

    def agent(state: _State) -> dict[str, Any]:
        guard()
        if not budget.take_call():
            if (first := state.get("retry_from")) is not None:
                return {"verified": first}
            return {"final": True, "pending": ()}
        return response(state, final=False)

    def tools(state: _State) -> dict[str, Any]:
        messages = list(state["messages"])
        pending = state["pending"]
        group: list[int] = []

        def append_result(
            call: ToolCall,
            text: str,
            search_summary: str | None,
            mails: Sequence[int] = (),
        ) -> None:
            if evidence_mode == "direct" and call.name == "semantic_search":
                index = len(messages)
                search_summaries[index] = f"{DATA_BANNER}\n{search_summary}" if search_summary else None
                if parallel:
                    group.append(index)
                else:
                    search_responses.append([index])
            skill = (
                next((s for s in deps.skills if s.name == call.args.get("name")), None)
                if call.name == "read_skill"
                else None
            )
            read_skill = (skill.name, hashlib.sha256(skill.body.encode()).hexdigest()) if skill else None
            append(
                messages,
                ToolMessage(text, tool_call_id=call.id, name=call.name),
                sorted(shown_mails(text).union(mails)),
                skill=read_skill,
            )

        if executor.parallel and sum(call.name in SUBAGENT_TOOLS for call in pending) >= 2:
            guard()
            started, offset = budget.elapsed, len(executor.steps)
            for call in pending:
                tool_start(call)
            try:
                outcomes = executor.execute_batch(pending)
            except Exception:
                for call in pending:
                    for entry in batch_traces.pop(call.id, ()):
                        trace(entry)
                    emit_tool_end(call, started, budget.elapsed, {}, "failed")
                raise
            for call, outcome, step in zip(pending, outcomes, executor.steps[offset:], strict=True):
                for entry in batch_traces.pop(call.id, ()):
                    trace(entry)
                emit_tool_end(call, outcome.started, outcome.ended, step, outcome.status, outcome.text)
                append_result(call, outcome.text, outcome.search_summary, outcome.mail_ids)
            if group:
                search_responses.append(group)
            return {"messages": messages, "pending": ()}

        for call in pending:
            guard()
            start, offset = budget.elapsed, len(executor.steps)
            marker = ledger.mark()
            search_summary = None
            tool_start(call)
            status = "failed"
            text = ""
            try:
                failed = False
                if budget.time_left() <= 0:
                    text = bounded("실행 시간 한도에 도달했습니다")
                else:
                    try:
                        with _tool_scope(call.id):
                            text = executor.execute(call)
                        search_summary = executor.search_summary
                    except InterruptedError:
                        raise
                    except Exception as error:
                        # 동시 실행처럼 그 호출만 실패로 돌려주고 질문은 이어 간다(규칙 14).
                        guard()
                        trace(
                            dict(
                                kind="error",
                                span=f"t:{call.id}",
                                exception=type(error).__name__,
                                message=str(error)[:2000],
                                traceback="".join(format_exception(error)),
                                recovered=True,
                            )
                        )
                        text, failed = executor.failure_text(error), True
                status = "failed" if failed else "done"
            finally:
                tool_end(call, start, offset, status, text)
            append_result(call, text, search_summary, ledger.mails_since(marker))
        if group:
            search_responses.append(group)
        return {"messages": messages, "pending": ()}

    def finalize(state: _State) -> dict[str, Any]:
        executor.notices.append("limit_reached")
        return response(state, final=True)

    def check_evidence(state: _State) -> dict[str, Any]:
        guard()
        started = budget.elapsed
        draft = state["draft"] or parse_draft("", known=ledger.numbers)
        if (kind := state.get("unsourced")) is not None:
            # 근거 없는 답은 확인할 단위가 없다(규칙 6의 예외).
            return {"verified": _Verified(draft, (), state["not_found"], ledger.numbers, unsourced=kind)}
        first = state.get("retry_from")
        prior: dict[VerificationKey, bool] | None = None
        if first is not None:
            prior = {}
            kept_before = set(first.keep)
            for i, unit in enumerate(first.draft.units):
                key = verification_key(unit)
                prior[key] = prior.get(key, True) and i in kept_before
        with check_scope("verify") as info:
            kept = verify(draft, deps=deps, ledger=ledger, budget=budget, check_cancel=guard, prior=prior)
            info.update(
                units=len(draft.units),
                kept=len(kept),
                removed=[
                    dict(text=u.text, reason="unsupported")
                    for i, u in enumerate(draft.units)
                    if i not in set(kept)
                ]
                + [dict(text=t, reason="unsourced") for t in draft.unsourced],
            )
        guard()
        attributed = dict(state["attributed"])
        current = _Verified(draft, kept, state["not_found"], ledger.numbers, attributed=attributed)
        kept_indices = set(kept)
        if (step := state.get("attribute_step")) is not None:
            counts = Counter(attributed[i] for i in kept_indices if i in attributed)
            executor.steps[step].update(
                verified=counts.total(), verified_ledger=counts["ledger"], verified_mail=counts["mail"]
            )
        unsupported = [u for i, u in enumerate(draft.units) if i not in kept_indices]
        removed = [dict(text=u.text, reason="unsupported") for u in unsupported]
        removed.extend(dict(text=t, reason="unsourced") for t in draft.unsourced)
        seconds = round(budget.elapsed - started, 3)
        emit(dict(type="verify", kept=len(kept), removed=removed))
        missing: list[str] = []
        answer = ""
        sent_back = False
        needs_evidence = bool(unsupported or draft.unsourced)
        if needs_evidence and first is None and can_send_back(state["final"]):
            if kept:
                answer = kept_markdown(draft, kept)
                missing = check_coverage(answer, current.not_found, after_verify=True)
                guard()
            sent_back = not kept or bool(missing)
        if needs_evidence or first is not None:
            executor.steps.append(
                dict(tool="check_evidence", removed=len(unsupported), sent_back=sent_back, seconds=seconds)
            )
        if sent_back:
            emit(
                dict(
                    type="draft",
                    attempt=observed.main_calls,
                    text=state["draft_text"],
                    outcome="verify",
                    removed_count=len(unsupported),
                    unsourced_count=len(draft.unsourced),
                )
            )
            correction = _evidence_correction(
                unsupported, missing, answer, current.not_found, draft.unsourced, sorted(ledger.numbers)
            )
            check_note("unsourced", outcome="sent_back", sent_back=True, message=correction)
            messages = list(state["messages"])
            if submit_id := state["submit_id"]:
                append(
                    messages,
                    ToolMessage(
                        "근거 확인 뒤 다시 제출해야 합니다.", tool_call_id=submit_id, name="submit_answer"
                    ),
                )
            append(
                messages,
                HumanMessage(correction),
                sorted(ledger.evidence_mails(n for u in draft.units for n in u.evidence)),
            )
            return {
                "draft": None,
                "messages": messages,
                "submit_id": None,
                "retry_from": current,
            }
        return {"verified": first if first is not None and len(kept) < len(first.keep) else current}

    def compose_answer(state: _State) -> dict[str, Any]:
        guard()
        verified = state["verified"]
        if verified is None:
            raise RuntimeError("missing_verification")
        draft = verified.draft
        kept = set(verified.keep)
        if task is not None:
            accept_kind()
        notices = tuple(dict.fromkeys(executor.notices)) if mode is None else ()
        if verified.unsourced is not None:
            answer = compose_unsourced(
                state["draft_text"],
                not_found=verified.not_found,
                notices=notices
                + ((verified.unsourced.notice,) if mode is None and verified.unsourced.notice else ()),
                strip_citations=mode is not None,
            )
        else:
            answer = compose(draft, ledger, keep=kept, not_found=verified.not_found, notices=notices)
        messages = list(state["messages"])
        lines = ["답변을 제출했습니다. 사용자에게 보인 답변:"]
        if answer.removed_count:
            for unit in answer_units(draft, kept):
                markers = (
                    "".join(f"[{n}]" for n in unit["citations"]) if unit["verified"] else "(근거 확인 안 됨)"
                )
                lines.append(f"{unit['text']} {markers}")
            lines.append(f"뺀 문장 {answer.removed_count}개")
        elif verified.unsourced is not None:
            lines.append(answer.answer_md)
        elif answer.answer_md:
            lines.append(kept_markdown(draft, kept))
        if answer.not_found:
            lines.append("확인하지 못한 것: " + ", ".join(answer.not_found))
        text = "\n".join(lines)
        if submit_id := state["submit_id"]:
            done_message: BaseMessage = ToolMessage(text, tool_call_id=submit_id, name="submit_answer")
            append(messages, done_message, answer.mail_ids)
        elif verified.unsourced is not None or draft.units or draft.unsourced:
            append(messages, HumanMessage(text), answer.mail_ids)
        removed: list[dict[str, Any]] = []
        for i, draft_unit in enumerate(draft.units):
            if i in kept:
                continue
            item: dict[str, Any] = dict(
                text=draft_unit.text, reason="unsupported", evidence=list(draft_unit.evidence)
            )
            if (layer := verified.attributed.get(i)) is not None:
                item.update(attributed=True, layer=layer)
            removed.append(item)
        removed.extend(dict(text=t, reason="unsourced") for t in draft.unsourced)
        process = dict(
            steps=executor.steps,
            searched=ledger.searched,
            research_count=ledger.research_used,
            removed=removed,
            # 확정 답이 인용한 근거 번호(진단용: 어느 도구 결과가 답으로 이어졌는지 센다).
            cited=sorted({n for i, u in enumerate(draft.units) if i in kept for n in u.evidence}),
            # 근거 번호마다 종류와 메일 번호만(글은 넣지 않음). 정답 메일이 메인에 갔는지 센다.
            ledger=[
                dict(n=n, kind=(e := ledger.get(n)).kind, mail=e.mail_id) for n in sorted(verified.numbers)
            ],
            # 단계별 모델 호출 수(진단용: 서브 에이전트가 호출을 얼마나 쓰는지).
            stage_calls=dict(observed.stage_calls),
            # 질문 분류(2026-12-02). 질문 글은 넣지 않는다.
            route=route_record(),
        )
        if mode is not None:
            process["mode"] = mode
        return {
            "messages": messages,
            "result": RunResult(
                answer,
                ledger,
                process,
                budget.calls,
                observed.calls,
                ledger.research_used,
            ),
        }

    graph = StateGraph(_State)
    for name, node in (
        ("prepare", prepare),
        ("agent", agent),
        ("tools", tools),
        ("finalize", finalize),
        ("verify", check_evidence),
        ("compose", compose_answer),
    ):
        graph.add_node(name, node)
    graph.add_edge(START, "prepare")
    graph.add_edge("prepare", "agent")
    graph.add_conditional_edges("agent", _after_agent, ["verify", "finalize", "tools", "compose"])
    graph.add_edge("tools", "agent")
    graph.add_edge("finalize", "verify")
    graph.add_conditional_edges("verify", _after_verify, ["agent", "compose"])
    graph.add_edge("compose", END)
    return graph.compile()


def run(
    question: str,
    history: Sequence[Turn] = (),
    *,
    deps: Deps,
    budget: Budget | None = None,
    check_cancel: Callable[[], None] = lambda: None,
    progress: Callable[[str], None] = lambda _: None,
    trace: Callable[[dict[str, Any]], None] = lambda _: None,
    event: Callable[[dict[str, Any]], None] | None = None,
    observe_ledger: Callable[[Ledger], None] = lambda _: None,
    observe_context: Callable[[MainContext], None] = lambda _: None,
    observe_measurement: Callable[[Measurement], None] = lambda _: None,
    summary: str = "",
    summary_upto_seq: int = 0,
    evidence_mode: EvidenceMode = "grader",
    parallel: bool = False,
    transcript: Sequence[BaseMessage] | None = None,
    ledger_state: dict[str, Any] | None = None,
    on_messages: Callable[[list[BaseMessage], list[list[int]]], None] = lambda *_: None,
    last_date: str | None = None,
    visible_mails: set[int] | None = None,
    start_number: int = 1,
    turn_id: int | None = None,
    measurement: Measurement | None = None,
    auto_compact: bool = True,
    auto_compact_pct: int = 100,
    skill_names: Sequence[str] = (),
    compaction_source: Callable[[], list[BaseMessage]] | None = None,
    on_compaction: Callable[[Compaction, list[BaseMessage]], None] = lambda *_: None,
    native_compact: NativeStyle | None = None,
    mode_before: str | None = None,
    previous_answer: str = "",
) -> RunResult:
    invoked_skill = None
    if command := parse_command(question):
        invoked_skill = next((skill for skill in deps.skills if skill.name == command.name), None)
        if invoked_skill is None:
            check_cancel()
            ledger = Ledger.load(ledger_state or {}, start_number=start_number)
            ledger.turn_id = turn_id
            observe_ledger(ledger)
            process = dict(steps=[dict(tool="invoke_skill", name=command.name, status="unknown")])
            return RunResult(compose_unsourced(unknown_command_text(command.name)), ledger, process, 0, 0, 0)
        question = command.rest or NO_TARGET
    if not question.strip() or len(question) > 2000:
        raise ValueError("invalid_question")
    budget = budget or Budget()
    graph = build_graph(
        question,
        history,
        deps=deps,
        budget=budget,
        check_cancel=check_cancel,
        trace=trace,
        node_progress=progress,
        event=event,
        observe_ledger=observe_ledger,
        observe_context=observe_context,
        observe_measurement=observe_measurement,
        summary=summary,
        summary_upto_seq=summary_upto_seq,
        evidence_mode=evidence_mode,
        parallel=parallel,
        transcript=transcript,
        ledger_state=ledger_state,
        on_messages=on_messages,
        last_date=last_date,
        visible_mails=visible_mails,
        start_number=start_number,
        turn_id=turn_id,
        measurement=measurement,
        auto_compact=auto_compact,
        auto_compact_pct=auto_compact_pct,
        skill_names=skill_names,
        compaction_source=compaction_source,
        on_compaction=on_compaction,
        native_compact=native_compact,
        invoked_skill=invoked_skill,
        mode_before=mode_before,
        previous_answer=previous_answer,
    )
    initial: _State = dict(
        messages=[],
        pending=(),
        draft=None,
        draft_text="",
        not_found=(),
        attributed=(),
        attribute_step=None,
        checked=False,
        plan_checked=False,
        list_checked=False,
        forced_search_attempted=False,
        unsourced=None,
        final=False,
        retry_from=None,
        verified=None,
        submit_id=None,
        result=None,
    )
    result = None
    progress("prepare")
    nodes: list[dict[str, object]] = []
    last_elapsed = budget.elapsed
    for update in graph.stream(
        initial, {"recursion_limit": budget.max_calls * 2 + 12}, stream_mode="updates"
    ):
        check_cancel()
        for node, values in update.items():
            elapsed = budget.elapsed
            nodes.append(
                dict(stage=node, elapsed_s=round(elapsed, 3), seconds=round(elapsed - last_elapsed, 3))
            )
            last_elapsed = elapsed
            following = {
                "prepare": "agent",
                "tools": "agent",
                "finalize": "verify",
                "compose": "done",
            }.get(node, "agent")
            if node == "agent":
                following = _after_agent(values)
            elif node == "verify":
                following = _after_verify(values)
            progress(following)
            if values.get("result") is not None:
                result = values["result"]
    if not isinstance(result, RunResult):
        raise RuntimeError("missing_result")
    result.process["nodes"] = nodes
    return result
