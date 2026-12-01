"""메인의 제출·한도·검증 경로를 코드로 강제하는 StateGraph."""

import json
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from functools import partial
from threading import Lock
from time import monotonic
from typing import Any, TypedDict

from langchain_core.messages import BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langgraph.graph import END, START, StateGraph

from mailmgr.core.llm.defaults import package_prompt
from mailmgr.core.llm.tools import ToolCall, ToolSpec, history_message
from mailmgr.features.qa.compact import compact, message_chars, trim_messages
from mailmgr.features.qa.coverage import (
    COVERAGE_MIN_S,
    MAX_LISTED,
    PART_CHARS,
    coverage_correction,
    plan_correction,
    previous_submission,
    uncovered_parts,
)
from mailmgr.features.qa.domain.answer import Answer, Draft, Unit, compose, kept_markdown, parse_draft
from mailmgr.features.qa.domain.context import Turn, history_text
from mailmgr.features.qa.domain.ledger import Ledger
from mailmgr.features.qa.domain.limits import Budget
from mailmgr.features.qa.explore import DATA_BANNER, row_header
from mailmgr.features.qa.ports import AttemptUsage, Deps, MainContext, QaLlm, TokenUsage, usage_sink
from mailmgr.features.qa.settings import EvidenceMode
from mailmgr.features.qa.skills import skill_catalog
from mailmgr.features.qa.tools import (
    MAIN_TOOLS,
    SUBAGENT_TOOLS,
    SUBMIT,
    Executor,
    batch_call_id,
    bounded,
    text_call,
    validate_call,
)
from mailmgr.features.qa.verify import VerificationKey, verification_key, verify

EVIDENCE_TOOLS = frozenset(
    spec.name for spec in MAIN_TOOLS if spec.name not in {"plan", "calculate", "submit_answer"}
)
FORCED_SEARCH_NOTICE = (
    "근거를 찾지 않고 답을 냈습니다. 아래는 질문 글로 찾은 근거입니다. "
    "근거를 읽고 답에 근거 번호를 붙여 submit_answer로 다시 내세요. "
    "더 필요하면 도구를 부르세요. 정말 메일에 없으면 다시 모른다고 내도 됩니다."
)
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
    summary: str = ""
    summary_upto_seq: int = 0
    # 러너가 채운다: 이 실행이 쓴 모델 토큰 누적(실패한 시도 포함).
    tokens: TokenUsage = field(default_factory=TokenUsage)


@dataclass(frozen=True)
class _Verified:
    draft: Draft
    keep: tuple[int, ...]
    not_found: tuple[str, ...]
    numbers: frozenset[int]


class _State(TypedDict):
    messages: list[BaseMessage]
    pending: tuple[ToolCall, ...]
    draft: Draft | None
    draft_text: str
    not_found: tuple[str, ...]
    rejected: bool
    # 이번 턴에 답 점검을 했는지. 되돌림은 한 턴에 한 번이다.
    checked: bool
    # 이번 질문에서 하위 질문 목록 확인(규칙 12)을 했는지. 한 번이다.
    plan_checked: bool
    forced_search_attempted: bool
    final: bool
    retry_from: _Verified | None
    verified: _Verified | None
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
        yield
    finally:
        tool_call_id.reset(token)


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
    ) -> None:
        self.llm, self.trace, self.calls = llm, trace, 0
        self.event, self.progress, self.main_calls = event, progress, 0
        self.observe_context = observe_context
        self.stage_calls: dict[str, int] = {}
        self._tool_usage: dict[str, TokenUsage] = {}
        self._calls_lock = Lock()
        self._worker_llm: ContextVar[QaLlm | None] = ContextVar("qa_worker_llm", default=None)

    @contextmanager
    def worker_scope(self, scope: Callable[[], AbstractContextManager[Deps]]) -> Iterator[Deps]:
        with scope() as deps:
            token = self._worker_llm.set(deps.llm)
            try:
                yield replace(deps, llm=self)
            finally:
                self._worker_llm.reset(token)

    def input_chars(self, stage: str, *, body_only: bool = False) -> int:
        llm = self._worker_llm.get() or self.llm
        return llm.input_chars(stage, body_only=True) if body_only else llm.input_chars(stage)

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
        threshold = 0
        last = (
            next((a for a in reversed(attempts) if a.tokens.input > 0), None)
            if main_request is not None
            else None
        )
        if main_request is not None and last is not None and last.context_limit > 0:
            sent_chars, max_tokens = main_request
            context = MainContext(last.tokens.input, last.context_limit, sent_chars)
            threshold = context.limit - max_tokens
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
                            threshold=threshold,
                            estimated=False,
                        )
                    )
                self.event(dict(type="tokens", **self.llm.usage().as_dict()))
        if context is not None:
            self.observe_context(context)

    def call(self, stage: str, messages: Sequence[BaseMessage], **kwargs: Any) -> Any:
        with self._calls_lock:
            self.calls += 1
            self.stage_calls[stage] = self.stage_calls.get(stage, 0) + 1
            call = self.calls
            if stage == "qa_main":
                self.main_calls += 1
            attempt = self.main_calls
        event = self.event
        thoughts: _ThinkingStream | None = None
        if event is not None:
            if stage == "qa_compact":
                self.progress("compact")
            event(dict(type="model_start", stage=stage, call=call))
            if stage == "qa_main":
                stream = thoughts = _ThinkingStream(
                    lambda text: event(dict(type="thinking_delta", call=call, attempt=attempt, text=text))
                )
                kwargs["on_thinking"] = stream.feed

                def delta(text: str) -> None:
                    # 초안 조각 앞의 생각을 먼저 내 순서를 지킨다.
                    stream.flush()
                    event(
                        dict(
                            type="draft_delta",
                            attempt=attempt,
                            text=text,
                            **({"reset": True} if text == "" else {}),
                        )
                    )

                kwargs["on_delta"] = delta
        tools = kwargs.get("tools") or ()
        details = dict(
            kind="model",
            stage=stage,
            messages=[_without_images(m.model_dump()) for m in messages],
            tools=[t.native() for t in tools],
        )
        attempts: list[AttemptUsage] = []
        main_request = None
        status = "failed"
        try:
            if stage == "qa_main":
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
        except Exception:
            self.trace(dict(**details, status="failed"))
            raise
        else:
            status = result.status
            self.trace(
                dict(
                    **details,
                    status=status,
                    response=result.text,
                    tool_calls=[dict(id=c.id, name=c.name, args=c.args) for c in result.tool_calls],
                )
            )
        finally:
            if thoughts is not None:
                thoughts.flush()
            self._model_end(stage, call, status, attempts, main_request)
        if event is not None and stage == "qa_compact":
            self.progress("prepare")
        return result


def correction(unsourced: Sequence[str], numbers: Sequence[int]) -> str:
    """되돌려 보낼 때 번호가 없는 문장과 쓸 수 있는 번호를 알려 준다.

    작은 모델은 "출처 없는 단위가 있다"는 일반 안내만으로는 고치지 못한다.
    """
    quoted = "\n".join(f"- {text[:120]}" for text in unsourced[:5])
    available = ", ".join(f"[{n}]" for n in numbers) or "없음"
    return (
        "아래 문장 끝에 근거 번호가 없어 답변에 넣을 수 없습니다.\n"
        f"{quoted}\n"
        f"지금까지 받은 근거 번호: {available}\n"
        "그 문장을 뒷받침하는 근거 번호를 문장 끝에 붙이세요(예: 납품일은 11월 20일입니다 [1]). "
        "뒷받침하는 근거가 없는 문장은 빼고 not_found에 짧은 이름만 넣으세요. "
        "submit_answer로 다시 제출하세요."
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
    removed: Sequence[Unit], missing: Sequence[str], answer: str, not_found: Sequence[str]
) -> str:
    lines = ["근거 확인에서 아래 단위를 뺐습니다."]
    for unit in removed:
        numbers = ", ".join(f"[{n}]" for n in unit.evidence)
        lines.append(f"- {unit.text[:PART_CHARS]} ({numbers}): {VERIFY_REASON}")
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
    summary: str = "",
    summary_upto_seq: int = 0,
    evidence_mode: EvidenceMode = "grader",
    parallel: bool = False,
) -> Any:
    ledger = Ledger()
    observe_ledger(ledger)
    batch_traces: dict[str, list[dict[str, Any]]] = {}
    trace_lock = Lock()

    def model_trace(entry: dict[str, Any]) -> None:
        if (call_id := batch_call_id.get()) is None:
            trace(entry)
        else:
            with trace_lock:
                batch_traces.setdefault(call_id, []).append(entry)

    observed = ObservedLlm(
        deps.llm, model_trace if parallel else trace, event, node_progress, observe_context=observe_context
    )
    emit = event or (lambda _: None)
    scope = partial(observed.worker_scope, deps.subagent_scope) if deps.subagent_scope is not None else None
    deps = replace(deps, llm=observed, subagent_scope=scope)
    if parallel:
        executor = Executor(deps, ledger, budget, check_cancel, evidence_mode=evidence_mode, parallel=True)
    elif evidence_mode == "direct":
        executor = Executor(deps, ledger, budget, check_cancel, evidence_mode="direct")
    else:
        executor = Executor(deps, ledger, budget, check_cancel)
    search_summaries: dict[int, str | None] = {}
    search_responses: list[list[int]] = []
    saved_summary, saved_seq = summary, summary_upto_seq
    addendum = package_prompt("qa_main.direct").strip() if evidence_mode == "direct" else ""
    if parallel:
        addendum = "\n\n".join(filter(None, (addendum, package_prompt("qa_main.parallel").strip())))
    # 스킬 목록은 시스템 프롬프트 끝에 붙인다(2026-11-29 사용자 결정).
    addendum = "\n\n".join(filter(None, (addendum, skill_catalog(deps.skills))))
    prompt_chars = len(package_prompt("qa_main")) + (len(addendum) + 2 if addendum else 0)
    base_chars = prompt_chars + len(json.dumps([t.native() for t in executor.specs], ensure_ascii=False))

    def guard() -> None:
        check_cancel()
        if budget.time_left(final=True) <= 0:
            raise TimeoutError("timeout")

    def can_send_back(final: bool) -> bool:
        return not final and not budget.exhausted and budget.time_left() >= COVERAGE_MIN_S

    def tool_start(call: ToolCall, forced: bool = False) -> None:
        emit(dict(type="tool_start", id=call.id, name=call.name, args=call.args, forced=forced))

    def tool_end(call: ToolCall, start: float, offset: int, status: str = "done") -> None:
        steps = executor.steps[offset:]
        step = steps[-1] if steps else {}
        emit_tool_end(call, start, budget.elapsed, step, status)

    def emit_tool_end(
        call: ToolCall, start: float, end: float, step: Mapping[str, object], status: str
    ) -> None:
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

    def force_search() -> str | None:
        call = ToolCall("forced-search", "semantic_search", {"query": question[:2000]})
        event = dict(kind="tool", name=call.name, args=call.args, forced=True)
        start, offset = budget.elapsed, len(executor.steps)
        tool_start(call, True)
        status = "failed"
        try:
            with _tool_scope(call.id):
                text = executor.execute(call, forced=True)
            guard()
            status = "done"
        except InterruptedError:
            raise
        except Exception:
            guard()
            trace(dict(**event, status="failed"))
            return None
        finally:
            tool_end(call, start, offset, status)
        trace(dict(**event, result=text))
        return text

    def check_coverage(answer: str, not_found: tuple[str, ...], *, after_verify: bool = False) -> list[str]:
        started = budget.elapsed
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
        executor.steps.append(
            dict(
                tool="check_coverage",
                uncovered=None if missing is None else len(missing),
                sent_back=sent_back,
                seconds=round(budget.elapsed - started, 3),
            )
        )
        trace(
            dict(kind="tool", name="check_coverage", args={}, result=json.dumps(missing, ensure_ascii=False))
        )
        return missing if sent_back and missing else []

    def prepare(state: _State) -> dict[str, Any]:
        nonlocal saved_summary, saved_seq
        guard()
        identity = deps.read.identity()
        now = deps.now()
        weekday = ("월", "화", "수", "목", "금", "토", "일")[now.weekday()]
        context = (
            f"오늘: {now.isoformat()} 요일: {weekday} PC 시간대: {now.tzname()}\n"
            f"사용자 이름: {identity.names}\n내 주소: {identity.addresses}\n"
        )
        # 내 소속(주소록)과 주요 업무(프로필)는 있을 때만 넣는다(2026-11-29 사용자 결정).
        if affiliation := " · ".join(v for v in (identity.org, identity.dept, identity.title) if v):
            context += f"내 소속: {affiliation}\n"
        if identity.work:
            context += f"내 주요 업무: {identity.work}\n"
        previous_turns: list[Turn] = []
        for turn in history:
            citations = turn.get("citations", ())
            if not isinstance(citations, (list, tuple)):
                citations = ()
            descriptors = []
            for citation in citations:
                if not isinstance(citation, Mapping):
                    continue
                descriptor = dict(citation)
                mid = descriptor.get("mail_id")
                rows = deps.read.rows([mid]) if type(mid) is int else []
                if rows:
                    descriptor["header"] = row_header(rows[0])
                descriptors.append(descriptor)
            previous_turns.append({**turn, "citations": descriptors})
        saved_summary, saved_seq = compact(
            previous_turns,
            llm=observed,
            budget=budget,
            check_cancel=guard,
            fixed_chars=base_chars + len(context) + len(question),
            summary=summary,
            summary_upto_seq=summary_upto_seq,
        )
        previous = history_text(previous_turns, summary=saved_summary, summary_upto_seq=saved_seq)
        return {"messages": [HumanMessage(context + "이전 대화:\n" + previous + "\n새 질문: " + question)]}

    def response(state: _State, *, final: bool) -> dict[str, Any]:
        guard()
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
        reserve = prompt_chars + len(json.dumps([t.native() for t in specs], ensure_ascii=False))
        context = list(state["messages"])
        for indices in search_responses[:-2]:
            for index in indices:
                if short := search_summaries[index]:
                    context[index] = context[index].model_copy(update={"content": short})
        available = deps.llm.input_chars("qa_main") - reserve
        messages = trim_messages(context, available)
        if sum(message_chars(m) for m in messages) > available:
            for index, short in search_summaries.items():
                if short and isinstance(messages[index], HumanMessage):
                    context[index] = context[index].model_copy(update={"content": short})
            messages = trim_messages(context, available)
        if final:
            messages.append(
                HumanMessage(
                    "실행 한도에 도달했습니다. 지금까지의 근거로 submit_answer만 호출하세요. "
                    "근거가 없으면 빈 답을 제출하세요."
                )
            )
        if sum(message_chars(m) for m in messages) + reserve > deps.llm.input_chars("qa_main"):
            if retry_from is not None:
                return {"verified": retry_from}
            draft_event("", "final")
            return {"final": True, "pending": (), "draft": parse_draft("", known=ledger.numbers)}
        try:
            sent = [SystemMessage(addendum), *messages] if addendum else messages
            result = deps.llm.call("qa_main", sent, tools=specs, time_left=budget.time_left(final=final))
        except InterruptedError:
            raise
        except Exception as exc:
            if retry_from is not None:
                guard()
                return {"verified": retry_from}
            if isinstance(exc, TimeoutError):
                guard()
                if budget.time_left() <= 0 and not final:
                    return {"final": final, "pending": (), "messages": messages}
            raise
        guard()
        pending = result.tool_calls if result.status == "done" else ()
        if result.status == "done" and not pending:
            # 로컬 모델이 도구 호출을 글로 쓴 경우: 인자 검사를 통과하는 한 개만 호출로 받는다.
            written = text_call(result.text, (s.name for s in specs))
            pending = (written,) if written else ()
        names = [c.name for c in pending]
        if len(names) > 1 and names.count("submit_answer") == 1 and set(names) == {"plan", "submit_answer"}:
            # 규칙 3의 예외(후보 9b): 같은 응답의 plan을 먼저 실행해 목록을 고친 뒤 제출로 받는다.
            # 답 직전 목록 고치기가 따로 메인 호출 한 번이 되지 않게 한다.
            for call in pending:
                if call.name == "plan":
                    start, offset = budget.elapsed, len(executor.steps)
                    tool_start(call)
                    text = executor.execute(call)
                    tool_end(call, start, offset)
                    trace(dict(kind="tool", name=call.name, args=call.args, result=text))
            pending = tuple(c for c in pending if c.name == "submit_answer")
        submitted = len(pending) == 1 and pending[0].name == "submit_answer"
        accepted: Draft | None = None
        if submitted:
            try:
                validate_call(pending[0])
                draft = parse_draft(pending[0].args["answer"], known=ledger.numbers)
                if draft.unsourced and not state["rejected"] and not final and retry_from is None:
                    draft_event(pending[0].args["answer"], "unsourced", unsourced_count=len(draft.unsourced))
                    return {
                        "messages": [
                            *messages,
                            HumanMessage(correction(draft.unsourced, sorted(ledger.numbers))),
                        ],
                        "pending": (),
                        "rejected": True,
                    }
                accepted = draft
            except (ValueError, TypeError):
                pass
        if accepted is not None:
            args = pending[0].args
            not_found = _real_not_found(args["not_found"])
            forced_search_attempted = state["forced_search_attempted"]
            if (
                retry_from is None
                and not forced_search_attempted
                and can_send_back(final)
                and not any(
                    step["tool"] in EVIDENCE_TOOLS and not step.get("repeated") and not step.get("invalid")
                    for step in executor.steps
                )
            ):
                forced_search_attempted = True
                evidence = force_search()
                if evidence is not None:
                    draft_event(args["answer"], "forced_search")
                    previous = previous_submission(args["answer"], not_found)
                    if evidence_mode == "direct":
                        search_responses.append([len(messages)])
                        search_summaries[len(messages)] = (
                            f"{FORCED_SEARCH_NOTICE}\n{DATA_BANNER}\n{executor.search_summary}\n{previous}"
                            if executor.search_summary is not None
                            else None
                        )
                    return {
                        "messages": [
                            *messages,
                            HumanMessage(f"{FORCED_SEARCH_NOTICE}\n{evidence}\n{previous}"),
                        ],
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
                    return {
                        "messages": [
                            *messages,
                            HumanMessage(plan_correction(unfinished, args["answer"], not_found)),
                        ],
                        "pending": (),
                        "plan_checked": True,
                        "forced_search_attempted": forced_search_attempted,
                    }
            # 자동 검색이 실패한 경우에도 다시 낼 호출·시간을 확인한 뒤 점검한다.
            if retry_from is None and not state["checked"] and can_send_back(final):
                missing = check_coverage(args["answer"], not_found)
                if missing:
                    draft_event(args["answer"], "coverage", missing=list(missing))
                    return {
                        "messages": [
                            *messages,
                            HumanMessage(coverage_correction(missing, args["answer"], not_found)),
                        ],
                        "pending": (),
                        "checked": True,
                        "plan_checked": plan_checked,
                        "forced_search_attempted": forced_search_attempted,
                    }
            draft_event(args["answer"], "final" if final else "accepted")
            trace(dict(kind="tool", name="submit_answer", args=args, result="accepted"))
            return {
                "draft": accepted,
                "draft_text": args["answer"],
                "not_found": not_found,
                "messages": messages,
                "pending": (),
                "final": final,
                "checked": True,
                "plan_checked": plan_checked,
                "forced_search_attempted": forced_search_attempted,
            }
        if final:
            draft_event(result.text, "final")
            return {"final": True, "pending": (), "draft": parse_draft("", known=ledger.numbers)}
        if not pending or any(c.name == "submit_answer" for c in pending):
            draft_event(pending[0].args.get("answer", "") if submitted else result.text, "invalid")
            if retry_from is not None:
                return {"verified": retry_from}
            return {
                "messages": [
                    *messages,
                    HumanMessage(
                        "도구는 글로 쓰지 말고 도구 호출로 부르세요. "
                        "근거가 더 필요하면 semantic_search 같은 도구를 호출하고, "
                        "답은 submit_answer 도구의 단독 호출로 내세요. 도구 인자를 확인하세요."
                    ),
                ],
                "pending": (),
            }
        # 앞에서부터 3개만 실행한다(Gemini는 첫 호출에 생각 서명을 둔다).
        pending = tuple(pending[:3])
        # 모델이 중복 ID를 보내도 메시지 쌍이 일치하게 로컬 ID를 부여한다.
        pending = tuple(replace(c, id=f"main-{budget.calls}-{i}") for i, c in enumerate(pending))
        # 표준 호출이면 모델이 돌려준 응답을 복사해 넣는다. 글로 쓴 호출(text_call)만 새로 만든다.
        ai = history_message(result.message if result.tool_calls else None, pending)
        return {"messages": [*messages, ai], "pending": pending}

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

        def append_result(call: ToolCall, text: str, search_summary: str | None) -> None:
            trace(dict(kind="tool", name=call.name, args=call.args, result=text))
            if evidence_mode == "direct" and call.name == "semantic_search":
                index = len(messages)
                search_summaries[index] = f"{DATA_BANNER}\n{search_summary}" if search_summary else None
                if parallel:
                    group.append(index)
                else:
                    search_responses.append([index])
            messages.append(ToolMessage(text, tool_call_id=call.id, name=call.name))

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
                emit_tool_end(call, outcome.started, outcome.ended, step, outcome.status)
                append_result(call, outcome.text, outcome.search_summary)
            if group:
                search_responses.append(group)
            return {"messages": messages, "pending": ()}

        for call in pending:
            guard()
            start, offset = budget.elapsed, len(executor.steps)
            search_summary = None
            tool_start(call)
            status = "failed"
            try:
                if budget.time_left() <= 0:
                    text = bounded("실행 시간 한도에 도달했습니다")
                else:
                    try:
                        with _tool_scope(call.id):
                            text = executor.execute(call)
                        search_summary = executor.search_summary
                    except TimeoutError:
                        guard()
                        if budget.time_left() > 0:
                            raise
                        text = bounded("실행 시간 한도에 도달했습니다")
                status = "done"
            finally:
                tool_end(call, start, offset, status)
            append_result(call, text, search_summary)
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
        first = state.get("retry_from")
        prior: dict[VerificationKey, bool] | None = None
        if first is not None:
            prior = {}
            kept_before = set(first.keep)
            for i, unit in enumerate(first.draft.units):
                key = verification_key(unit)
                prior[key] = prior.get(key, True) and i in kept_before
        kept = verify(draft, deps=deps, ledger=ledger, budget=budget, check_cancel=guard, prior=prior)
        guard()
        current = _Verified(draft, kept, state["not_found"], ledger.numbers)
        kept_indices = set(kept)
        unsupported = [u for i, u in enumerate(draft.units) if i not in kept_indices]
        removed = [dict(text=u.text, reason="unsupported") for u in unsupported]
        removed.extend(dict(text=t, reason="unsourced") for t in draft.unsourced)
        seconds = round(budget.elapsed - started, 3)
        emit(dict(type="verify", kept=len(kept), removed=removed))
        missing: list[str] = []
        answer = ""
        sent_back = False
        if unsupported and first is None and can_send_back(state["final"]):
            if kept:
                answer = kept_markdown(draft, kept)
                missing = check_coverage(answer, current.not_found, after_verify=True)
                guard()
            sent_back = not kept or bool(missing)
        if unsupported or first is not None:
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
                )
            )
            correction = _evidence_correction(unsupported, missing, answer, current.not_found)
            return {
                "draft": None,
                "messages": [*state["messages"], HumanMessage(correction)],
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
        answer = compose(
            draft,
            ledger,
            keep=kept,
            not_found=verified.not_found,
            notices=tuple(dict.fromkeys(executor.notices)),
        )
        removed = [
            dict(text=u.text, reason="unsupported", evidence=list(u.evidence))
            for i, u in enumerate(draft.units)
            if i not in kept
        ]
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
        )
        return {
            "result": RunResult(
                answer,
                ledger,
                process,
                budget.calls,
                observed.calls,
                ledger.research_used,
                saved_summary,
                saved_seq,
            )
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
    summary: str = "",
    summary_upto_seq: int = 0,
    evidence_mode: EvidenceMode = "grader",
    parallel: bool = False,
) -> RunResult:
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
        summary=summary,
        summary_upto_seq=summary_upto_seq,
        evidence_mode=evidence_mode,
        parallel=parallel,
    )
    initial: _State = dict(
        messages=[],
        pending=(),
        draft=None,
        draft_text="",
        not_found=(),
        rejected=False,
        checked=False,
        plan_checked=False,
        forced_search_attempted=False,
        final=False,
        retry_from=None,
        verified=None,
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
