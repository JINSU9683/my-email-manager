"""서버 소유 단일 실행 관리자. 대기 중에는 쓰기 연결의 트랜잭션을 열지 않는다."""

import logging
import sqlite3
import traceback
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import closing, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from pathlib import Path
from threading import Event, RLock, Thread, Timer, current_thread, get_ident
from time import monotonic
from typing import Any

from langchain_core.messages import BaseMessage, HumanMessage, SystemMessage, ToolMessage

from mailmgr.core.config import ConfigStore, default_config_store
from mailmgr.core.llm.config import load_stage
from mailmgr.core.llm.defaults import package_prompt
from mailmgr.core.llm.gateway import (
    CONTEXT_MARGIN_TOKENS,
    BudgetExhausted,
    LlmUnavailable,
    parallel_evaluation_calls,
)
from mailmgr.core.llm.rate_limit import PROCESS_RATE_LIMITER, RateLimited
from mailmgr.core.llm.tools import ToolSpec, ToolsUnsupported
from mailmgr.core.store import Store, connect
from mailmgr.core.store.db import DB_FILE
from mailmgr.features.qa import store as persistence
from mailmgr.features.qa import trace
from mailmgr.features.qa.compact import (
    SUMMARY_KEY,
    Compaction,
    ContextFull,
    Measurement,
    NativeRequest,
    NativeStyle,
    compact_messages,
    estimate,
    measure,
    message_chars,
    native_instruction,
    threshold,
)
from mailmgr.features.qa.domain.context import Turn
from mailmgr.features.qa.domain.ledger import Ledger
from mailmgr.features.qa.domain.limits import FINAL_GRACE_S, Budget
from mailmgr.features.qa.events import EventBuffer, cursor_events
from mailmgr.features.qa.failure import Failure, classify
from mailmgr.features.qa.graph import ObservedLlm, RunResult, main_addendum, run
from mailmgr.features.qa.ports import DEFAULT_RATIO, ContextConfig, Deps, MainContext, QaReadPort, TokenUsage
from mailmgr.features.qa.route import PREVIOUS_ANSWER_CHARS
from mailmgr.features.qa.schema import CHAT_DB_FILE
from mailmgr.features.qa.settings import (
    AGENT_STAGES,
    Limits,
    QaRoutes,
    load_limits,
    load_trace_enabled,
    qa_route,
    remote_routes,
    use_remote_routes,
)
from mailmgr.features.qa.tools import Executor
from mailmgr.features.qa.transcript import (
    DEFAULT_FORMAT,
    FORMAT_KEY,
    SKILL_KEY,
    Dialogue,
    Transcript,
    model_messages,
)
from mailmgr.features.qa.verify import VerifyFailed

logger = logging.getLogger(__name__)
# 턴 기록을 마칠 때 상세 기록 폴더를 다시 정리하는 간격(초). 그 사이에는 쓴 크기만 더해 상한을 본다.
TRACE_PRUNE_EVERY = 600.0
question_cancelled: ContextVar[Callable[[], bool] | None] = ContextVar("question_cancelled", default=None)


class Busy(RuntimeError):
    def __init__(self) -> None:
        super().__init__("질문 또는 답변 평가가 실행 중입니다")


@dataclass
class _Execution:
    turn_id: int | None
    instructions: str = ""
    routes: QaRoutes | None = None
    started: float = field(default_factory=monotonic)
    cancel: Event = field(default_factory=Event)
    stage: str = "prepare"
    thread: Thread | None = None
    events: EventBuffer = field(default_factory=EventBuffer)
    ledger: Ledger | None = None
    context: MainContext | None = None
    # 상세 기록과 실패 진단(기록을 꺼도 진단은 센다). 실패 원인은 끝낸 쪽이 남긴다.
    recorder: trace.Recorder | None = None
    failure: dict[str, Any] | None = None
    # 강제 종료 타이머가 멈춘 실행. 중지(InterruptedError)가 아니라 시간 한도로 끝낸다.
    timed_out: bool = False
    # 이 실행의 LLM 누적을 읽는 함수와 시작 시점 기준값. 같은 LLM 객체를 여러 실행이 써도 차이만 센다.
    usage: Callable[[], TokenUsage] | None = None
    baseline: TokenUsage = field(default_factory=TokenUsage)

    @property
    def remote(self) -> bool:
        return self.routes is not None

    def tokens(self) -> TokenUsage:
        return self.usage() - self.baseline if self.usage is not None else TokenUsage()


@dataclass
class _Evaluation:
    owner: int
    routes: QaRoutes | None
    parallel: bool
    executions: dict[int, _Execution] = field(default_factory=dict)
    stopped: bool = False
    closing: bool = False

    @property
    def remote(self) -> bool:
        return self.routes is not None


def tokens_of(exc: BaseException) -> TokenUsage:
    """run_once가 실패한 실행에 붙여 둔 토큰 누적. 없으면 0이다."""
    value = getattr(exc, "qa_tokens", None)
    return value if isinstance(value, TokenUsage) else TokenUsage()


def error_code(exc: Exception) -> str:
    if isinstance(exc, ContextFull):
        return "context_full"
    if isinstance(exc, (TimeoutError, BudgetExhausted)):
        return "timeout"
    if isinstance(exc, ToolsUnsupported):
        return "tools_unsupported"
    if isinstance(exc, LlmUnavailable):
        return "llm_unavailable"
    if isinstance(exc, RateLimited):
        return "rate_limited"
    if isinstance(exc, VerifyFailed):
        return "verify_failed"
    return "internal"


def failure_of(exc: BaseException) -> dict[str, Any] | None:
    """run_once가 실패한 실행에 붙여 둔 실패 원인. 없으면 None이다."""
    value = getattr(exc, "qa_failure", None)
    return value if isinstance(value, dict) else None


def trace_path_of(exc: BaseException) -> str | None:
    value = getattr(exc, "qa_trace", None)
    return value if isinstance(value, str) else None


def _failure(execution: "_Execution", exc: BaseException, code: str) -> dict[str, Any]:
    recorder = execution.recorder
    stage, span, span_exception = recorder.context() if recorder is not None else (None, None, None)
    return classify(
        exc,
        code,
        stage=stage,
        span=span,
        last_ok_span=recorder.last_ok_span if recorder is not None else None,
        span_exception=span_exception,
        causes=_failure_causes(exc),
        at=_failure_location(exc),
    ).as_dict()


def failure_outside(exc: Exception) -> dict[str, Any]:
    """러너 밖(평가 후처리 등)에서 난 예외의 실패 원인. 메시지 없이 종류·감싼 종류·위치만 남긴다."""
    return classify(exc, error_code(exc), causes=_failure_causes(exc), at=_failure_location(exc)).as_dict()


def _failure_location(exc: BaseException, frames: int = 6) -> str:
    """예외 메시지 없이 마지막 몇 단계의 파일 이름·줄·함수만 돌려준다."""
    stack = traceback.extract_tb(exc.__traceback__)[-frames:]
    return " < ".join(f"{Path(frame.filename).name}:{frame.lineno} {frame.name}" for frame in reversed(stack))


def failure_summary(exc: BaseException) -> dict[str, str]:
    """예외 메시지 없이 종류·감싼 예외 종류·위치만 돌려준다(메시지에 질문·메일 내용이 섞일 수 있다)."""
    return {
        "exception_type": type(exc).__name__,
        "causes": _failure_causes(exc),
        "stack_summary": _failure_location(exc),
    }


def _failure_causes(exc: BaseException) -> str:
    """감싼 예외의 종류만 바깥에서 안쪽 순서로 잇는다."""
    names: list[str] = []
    seen: set[int] = set()
    current = exc.__cause__ or exc.__context__
    while current is not None and id(current) not in seen and len(names) < 5:
        seen.add(id(current))
        names.append(type(current).__name__)
        current = current.__cause__ or current.__context__
    return ",".join(names) or "-"


def _mail_exists(conn: sqlite3.Connection, mail_id: int) -> bool:
    return conn.execute("SELECT 1 FROM mail WHERE id=?", (mail_id,)).fetchone() is not None


class QaRunner:
    """deps_factory는 작업 스레드 자신의 Store에 읽기·검색·LLM을 조립한다."""

    def __init__(
        self,
        data_dir: Path,
        deps_factory: Callable[[Store], Deps],
        *,
        config: ConfigStore | None = None,
        activity: Callable[[], None] = lambda: None,
        parallel_allowed: Callable[[], bool] = lambda: False,
    ) -> None:
        self.data_dir, self.deps_factory = data_dir, deps_factory
        self.config = config or default_config_store()
        self.activity, self.lock = activity, RLock()
        self.parallel_allowed = parallel_allowed
        self.trace_max_total = trace.MAX_TOTAL_BYTES
        self.trace_prune_every = TRACE_PRUNE_EVERY
        self._trace_lock = RLock()
        self._trace_total = 0
        self._trace_pruned_at = monotonic()
        self._requests: dict[int, _Execution] = {}
        self._manual: dict[int, _Execution] = {}
        self._evaluation: _Evaluation | None = None
        self._standalone: dict[int, _Execution] = {}
        self._closed = False
        # 압축 실험이 요약 지시를 바꿔 끼울 때만 쓴다(설정 폴더·패키지 파일은 건드리지 않음).
        self.compact_prompt: str | None = None
        store = self._store()
        try:
            with closing(store.reader()) as conn:
                running = persistence.running_turn_ids(conn)
            # 파일 일은 쓰기 트랜잭션 밖에서 한다(응답성 지침).
            last_ok = {tid: trace.close_interrupted(self.data_dir, tid) for tid in running}
            with store.batch() as conn:
                persistence.fail_interrupted(conn, last_ok)
            self._prune(store)
        finally:
            store.close()

    def _store(self) -> Store:
        return Store(self.data_dir, db_file=CHAT_DB_FILE, config=self.config)

    def _read_mail(self) -> sqlite3.Connection:
        return connect(self.data_dir / DB_FILE, readonly=True)

    def _sync_purges(self, chat: Store) -> None:
        with closing(self._read_mail()) as mail:
            persistence.sync_purges(chat.writer, mail)

    def _prune(self, store: Store) -> None:
        conn = store.reader()
        try:
            live = {r[0] for r in conn.execute("SELECT id FROM qa_turn")}
        finally:
            conn.close()
        total = trace.prune(self.data_dir, live, max_total=self.trace_max_total)
        with self._trace_lock:
            self._trace_total, self._trace_pruned_at = total, monotonic()

    def _note_trace(self, written: int) -> None:
        """기록을 마친 턴·문항 뒤(실행 스레드)에 상한을 본다. 서버를 며칠 켜 두어도 상한을 지킨다.

        매번 폴더를 훑지 않도록 마지막 정리 뒤 간격이 지났거나, 마지막 정리 크기에 그 뒤 쓴 크기를 더해
        상한을 넘을 때만 정리한다. 정리 실패는 질문을 멈추지 않는다.
        """
        with self._trace_lock:
            self._trace_total += written
            due = (
                self._trace_total > self.trace_max_total
                or monotonic() - self._trace_pruned_at >= self.trace_prune_every
            )
            if not due:
                return
            self._trace_pruned_at = monotonic()  # 같은 때 끝난 다른 턴이 겹쳐 정리하지 않게
        try:
            store = self._store()
            try:
                self._prune(store)
            finally:
                store.close()
        except Exception as error:
            logger.warning("qa_trace_prune_failed exception=%s", type(error).__name__)

    def busy(self) -> bool:
        with self.lock:
            return bool(self._requests or self._standalone or self._evaluation)

    @property
    def running_turn_id(self) -> int | None:
        with self.lock:
            return next((item.turn_id for item in self._requests.values() if item.turn_id is not None), None)

    def _check_open(self) -> None:
        if self._closed:
            raise RuntimeError("runner_closed")

    def _check_admission(self, conversation_id: int | None) -> None:
        self._check_open()
        if conversation_id in self._requests or (
            self._evaluation is not None and not self._evaluation.remote
        ):
            raise Busy()

    def _turn_request(self, turn_id: int) -> _Execution | None:
        return next((item for item in self._requests.values() if item.turn_id == turn_id), None)

    def _enqueue(self, conversation_id: int, execution: _Execution) -> None:
        self._requests[conversation_id] = execution
        self._dispatch()
        if execution.thread is None:
            execution.events.emit(dict(type="stage", node="queued"))

    def dispatch_waiting(self) -> None:
        with self.lock:
            self._dispatch()

    def _dispatch(self) -> None:
        """호출자가 잠금을 잡고 들어온다. 앞에서 기다리는 로컬 실행부터 시작한다."""
        if self._closed or not any(item.thread is None for item in self._requests.values()):
            return
        evaluation = self._evaluation
        if evaluation is not None and not evaluation.remote:
            return
        working = [item for item in self._requests.values() if item.thread is not None]
        running = [*working, *self._standalone.values()]
        if any(not item.remote for item in running):
            return
        routes = remote_routes(self.config)
        remote = routes is not None
        if not remote and (running or evaluation is not None):
            return
        slots = load_limits(self.config).max_concurrent - len(working) if remote else 1
        for cid, execution in self._requests.items():
            if slots <= 0:
                break
            if execution.thread is not None:
                continue
            execution.routes = routes
            execution.stage = "prepare" if execution.turn_id is not None else "compact"
            execution.started = monotonic()
            execution.thread = Thread(
                target=self._request_worker,
                args=(cid, execution),
                name=f"qa-turn-{execution.turn_id}" if execution.turn_id is not None else f"qa-compact-{cid}",
                daemon=True,
            )
            execution.thread.start()
            slots -= 1

    def _request_worker(self, conversation_id: int, execution: _Execution) -> None:
        try:
            with (
                use_remote_routes(execution.routes),
                parallel_evaluation_calls() if execution.remote else nullcontext(),
            ):
                if execution.turn_id is None:
                    self._compact_worker(conversation_id, execution.instructions, execution)
                else:
                    self._worker(execution)
        finally:
            with self.lock:
                del self._requests[conversation_id]
                self._dispatch()

    def _activity(self, execution: _Execution) -> None:
        if not execution.remote:
            self.activity()

    def _context_config(self, deps: Deps) -> ContextConfig:
        stage = load_stage(self.config, "qa_main")
        describe = getattr(deps.llm, "context_config", None)
        config = describe() if describe is not None else None
        if isinstance(config, ContextConfig) and config.limit:
            return config
        return ContextConfig(f"{stage.endpoint}/{stage.model}", stage.num_ctx, stage.max_tokens)

    def _main_parts(self, deps: Deps, limits: Limits) -> tuple[str, Sequence[ToolSpec]]:
        """메인 호출에 붙는 시스템 추가분과 도구 정의(그래프가 첫 메인 호출에 쓰는 것과 같다)."""
        parallel = limits.parallel_subagents == "auto" and self.parallel_allowed()
        profile = main_addendum(deps, limits.evidence_mode, parallel)
        specs = Executor(
            deps, Ledger(), Budget(), lambda: None, evidence_mode=limits.evidence_mode, parallel=parallel
        ).specs
        return profile, specs

    def native_style(self) -> NativeStyle:
        """요약 지시는 설정 폴더 프롬프트 파일(없으면 패키지 기본).

        호출의 출력 상한은 qa_main 출력 최대 토큰(생각 토큰 자리 포함), 요약 글의 분량 상한은 qa_compact 출력
        최대 토큰이다.
        """
        prompt = (
            self.compact_prompt
            or self.config.read_text("prompts/qa_main.compact.md")
            or package_prompt("qa_main.compact")
        )
        return NativeStyle(
            prompt,
            load_stage(self.config, "qa_main").max_tokens,
            load_stage(self.config, "qa_compact").max_tokens,
        )

    def _context_parts(self, deps: Deps, messages: Sequence[BaseMessage], limits: Limits) -> dict[str, int]:
        profile, specs = self._main_parts(deps, limits)
        prompt = qa_route(self.config, "qa_main")[0].system_prompt or ""
        system = len(prompt) + len(profile) + (2 if prompt and profile else 0)
        overhead = getattr(deps.llm, "main_request_overhead", None)
        if overhead is None:
            from mailmgr.core.llm.tools import json_instruction

            tool_chars = len(json_instruction(specs))
        else:
            tool_chars = max(0, overhead(specs, has_addendum=bool(profile))[0] + len(profile) - system)
        parts = dict(system=system, tools=tool_chars, summary=0, messages=0, tool_results=0)
        for message in messages:
            if message.response_metadata.get(SUMMARY_KEY):
                key = "summary"
            else:
                key = "tool_results" if isinstance(message, ToolMessage) else "messages"
            parts[key] += message_chars(message)
        return parts

    def _estimate_context(
        self, deps: Deps, dialogue: Dialogue, stored: Measurement | None
    ) -> tuple[dict[str, Any], list[BaseMessage], set[int], float | None, int]:
        limits = load_limits(self.config)
        config = self._context_config(deps)
        messages, visible = dialogue.request(deps.read)
        parts = self._context_parts(deps, messages, limits)
        overhead = parts["system"] + parts["tools"]
        size = sum(parts.values()) - overhead
        tokens, estimated, ratio = measure(config.model, stored, size, overhead)
        cutoff = threshold(config.limit, config.max_tokens, limits.auto_compact_pct)
        total = max(1, sum(parts.values()))
        breakdown = []
        used_chars = used_tokens = 0
        for key, chars in parts.items():
            used_chars += chars
            boundary = round(tokens * used_chars / total)
            breakdown.append({"key": key, "tokens": boundary - used_tokens})
            used_tokens = boundary
        breakdown.extend(
            (
                {"key": "reserve", "tokens": config.limit - cutoff},
                {"key": "free", "tokens": max(0, cutoff - tokens)},
            )
        )
        return (
            dict(
                tokens=tokens,
                estimated=estimated,
                limit=config.limit,
                threshold=cutoff,
                auto_compact=limits.auto_compact,
                auto_compact_pct=limits.auto_compact_pct,
                breakdown=breakdown,
            ),
            messages,
            visible,
            ratio,
            overhead,
        )

    def _context_info(
        self,
        conn: sqlite3.Connection,
        conversation_id: int,
        deps: Deps,
        dialogue: Dialogue,
    ) -> tuple[dict[str, Any], list[BaseMessage], set[int], float | None, int]:
        info, messages, visible, ratio, overhead = self._estimate_context(
            deps, dialogue, persistence.load_measurement(conn, conversation_id)
        )
        last = conn.execute(
            "SELECT * FROM qa_compaction WHERE conversation_id=? ORDER BY id DESC LIMIT 1",
            (conversation_id,),
        ).fetchone()
        return dict(info, last_compaction=dict(last) if last else None), messages, visible, ratio, overhead

    def context(self, conversation_id: int) -> dict[str, Any]:
        with closing(self._store()) as chat, closing(chat.reader()) as conn:
            if not conn.execute("SELECT 1 FROM qa_conversation WHERE id=?", (conversation_id,)).fetchone():
                raise KeyError(conversation_id)
            dialogue = Transcript().dialogue(conn, conversation_id)
            with closing(Store(self.data_dir, config=self.config)) as mail:
                return self._context_info(conn, conversation_id, self.deps_factory(mail), dialogue)[0]

    def start_compaction(self, conversation_id: int, instructions: str) -> None:
        with self.lock:
            self._check_admission(conversation_id)
            with closing(self._store()) as chat:
                self._sync_purges(chat)
            value = self.context(conversation_id)
            if value["tokens"] < 2000 or not any(
                part["tokens"]
                for part in value["breakdown"]
                if part["key"] in {"summary", "messages", "tool_results"}
            ):
                raise ValueError("too_small")
            execution = self._manual[conversation_id] = _Execution(
                None, instructions=instructions, stage="queued"
            )
            self._enqueue(conversation_id, execution)

    def compaction_status(self, conversation_id: int, after: int = 0) -> dict[str, Any] | None:
        with self.lock:
            execution = self._manual.get(conversation_id)
            if execution is None:
                return None
            return {
                "status": "done" if execution.events.finished else "running",
                "stage": execution.stage,
                **execution.events.snapshot(after),
            }

    def stop_compaction(self, conversation_id: int) -> bool:
        with self.lock:
            execution = self._manual.get(conversation_id)
            if execution is None or execution.events.finished or execution.stage == "done":
                return False
            execution.cancel.set()
            if execution.thread is None:
                execution.stage = "stopped"
                execution.events.end("stopped")
                del self._requests[conversation_id]
                self._dispatch()
            return True

    def discard_compaction(self, conversation_id: int) -> None:
        with self.lock:
            self.stop_compaction(conversation_id)
            self._manual.pop(conversation_id, None)

    def _summarize_dialogue(
        self,
        deps: Deps,
        info: dict[str, Any],
        messages: list[BaseMessage],
        ratio: float | None,
        overhead: int,
        skill_names: Sequence[str],
        instructions: str,
        *,
        check: Callable[[], None],
        emit: Callable[[dict[str, Any]], None],
        activity: Callable[[str], None],
        wait_owner: Thread | None,
    ) -> tuple[Compaction, list[BaseMessage]]:
        """수동 압축의 요약: 턴의 메인 호출과 같은 시스템 추가분·도구 정의·메시지 사본 끝에 요약 지시 하나(A),
        안 되면 글 방식(B). 저장 대화와 압축 실험의 평가 대화가 같이 쓴다."""
        limits = load_limits(self.config)
        budget = Budget(
            limits.max_calls,
            limits.time_limit_s,
            clock=lambda: monotonic() - PROCESS_RATE_LIMITER.server_delay(thread=wait_owner),
        )
        observed = ObservedLlm(
            deps.llm, lambda _: None, emit, activity, auto_compact_pct=limits.auto_compact_pct
        )
        origin = getattr(deps.llm, "main_message_format", lambda: DEFAULT_FORMAT)()
        profile, specs = self._main_parts(deps, limits)
        style = self.native_style()
        before = info["tokens"]
        needed = (
            before
            + round(len(native_instruction(style, instructions, ratio)) * (ratio or DEFAULT_RATIO))
            + style.max_tokens
        )
        native = NativeRequest(
            [SystemMessage(profile), *model_messages(messages, origin)],
            specs,
            style,
            fits=not info["limit"] or needed <= info["limit"] - CONTEXT_MARGIN_TOKENS,
        )
        started, used = monotonic(), observed.usage()
        compacted = compact_messages(
            messages,
            llm=observed,
            budget=budget,
            check_cancel=check,
            today=deps.now().date().isoformat(),
            skills=deps.skills,
            names=skill_names,
            ratio=ratio,
            instructions=instructions,
            native=native,
        )
        replacement = compacted.messages
        for message in replacement:
            message.response_metadata[FORMAT_KEY] = origin
        after = estimate(None, sum(map(message_chars, replacement)) + overhead, ratio)
        record = Compaction(
            "manual",
            instructions,
            compacted.summary,
            before,
            after,
            compacted.method,
            compacted.reason,
            compacted.truncated,
            monotonic() - started,
            observed.usage() - used,
        )
        return record, replacement

    def compact_once(self, history: Sequence[Turn], instructions: str = "") -> Compaction:
        """평가 대화(`EvaluationHistory`)를 수동 압축한다(압축 실험).

        저장 대화의 수동 압축과 같은 요약 경로다.
        """
        dialogue = getattr(history, "dialogue", None)
        if dialogue is None:
            raise ValueError("missing_dialogue")

        def execute(execution: _Execution, store: Store, thread: Thread | None) -> Compaction:
            self._check(execution)
            token = question_cancelled.set(execution.cancel.is_set)
            try:
                deps = self.deps_factory(store)
                execution.usage, execution.baseline = deps.llm.usage, deps.llm.usage()
                info, messages, _, ratio, overhead = self._estimate_context(
                    deps, dialogue, dialogue.measurement
                )
                record, replacement = self._summarize_dialogue(
                    deps,
                    info,
                    messages,
                    ratio,
                    overhead,
                    dialogue.skill_names,
                    instructions,
                    check=lambda: self._check(execution),
                    emit=lambda _: None,
                    activity=lambda _: self._activity(execution),
                    wait_owner=thread,
                )
            finally:
                question_cancelled.reset(token)
            dialogue.compact(replacement)
            if dialogue.measurement is not None:
                dialogue.measurement = replace(dialogue.measurement, valid=False)
            dialogue.compactions.append(record)
            return record

        return self._run_once(execute)

    def _compact_worker(self, conversation_id: int, instructions: str, execution: _Execution) -> None:
        emit = execution.events.emit
        before = 0
        status = "failed"
        token = question_cancelled.set(execution.cancel.is_set)
        try:
            self._check(execution)
            self._activity(execution)
            with closing(self._store()) as chat, closing(Store(self.data_dir, config=self.config)) as mail:
                deps = self.deps_factory(mail)
                transcript = Transcript()
                with closing(chat.reader()) as conn:
                    if not conn.execute(
                        "SELECT 1 FROM qa_conversation WHERE id=?", (conversation_id,)
                    ).fetchone():
                        raise InterruptedError("stopped")
                    dialogue = transcript.dialogue(conn, conversation_id)
                    info, messages, visible, ratio, overhead = self._context_info(
                        conn, conversation_id, deps, dialogue
                    )
                before = info["tokens"]
                emit(
                    dict(type="compact_start", trigger="manual", before=before, after=None, status="running")
                )
                record, replacement = self._summarize_dialogue(
                    deps,
                    info,
                    messages,
                    ratio,
                    overhead,
                    dialogue.skill_names,
                    instructions,
                    check=lambda: self._check(execution),
                    emit=emit,
                    activity=lambda _: self._activity(execution),
                    wait_owner=current_thread() if execution.remote else None,
                )
                after = record.after
                with self.lock:
                    with chat.batch() as conn:
                        self._check(execution)
                        if not conn.execute(
                            "SELECT 1 FROM qa_conversation WHERE id=?", (conversation_id,)
                        ).fetchone():
                            raise InterruptedError("stopped")
                        _check_visibility(deps.read, visible)
                        transcript.replace_with_summary(
                            conn,
                            conversation_id,
                            replacement[0],
                            None,
                            following=replacement[1:],
                            visible_mails=visible,
                        )
                        persistence.record_compaction(conn, conversation_id, None, record)
                    execution.stage = "done"
                status = "done"
                emit(
                    dict(
                        type="compact_end",
                        trigger="manual",
                        before=before,
                        after=after,
                        status=status,
                        method=record.method,
                        truncated=record.truncated,
                    )
                )
                emit(
                    dict(
                        type="context",
                        tokens=after,
                        limit=info["limit"],
                        threshold=info["threshold"],
                        estimated=True,
                    )
                )
        except InterruptedError:
            status = "stopped"
        except Exception as exc:
            logger.info("qa_compact_failed conversation_id=%d error=%s", conversation_id, type(exc).__name__)
            emit(dict(type="notice", code="compact_failed"))
        finally:
            question_cancelled.reset(token)
            if status != "done":
                emit(dict(type="compact_end", trigger="manual", before=before, after=None, status=status))
            execution.events.end(status, "compact_failed" if status == "failed" else None)

    def start(self, conversation_id: int | None, question: str) -> tuple[int, int]:
        with self.lock:
            self._check_admission(conversation_id)
            store = self._store()
            try:
                self._sync_purges(store)
                self._prune(store)
                with store.batch() as conn:
                    cid, tid = persistence.create_turn(conn, question, conversation_id=conversation_id)
            finally:
                store.close()
            self._enqueue(cid, _Execution(tid, stage="queued"))
            return cid, tid

    def retry(self, turn_id: int) -> tuple[int, int]:
        with self.lock:
            self._check_admission(None)
            store = self._store()
            try:
                self._sync_purges(store)
                self._prune(store)
                with store.batch() as conn:
                    turn = persistence.get_turn(conn, turn_id)
                    if turn is None:
                        raise KeyError(turn_id)
                    cid = int(turn["conversation_id"])
                    self._check_admission(cid)
                    if not persistence.retry_turn(conn, turn_id):
                        raise ValueError("invalid_retry")
            finally:
                store.close()
            self._enqueue(cid, _Execution(turn_id, stage="queued"))
            return cid, turn_id

    def _check(self, execution: _Execution) -> None:
        if execution.cancel.is_set():
            raise InterruptedError("stopped")

    def _progress(self, execution: _Execution, node: str) -> None:
        self._check(execution)
        with self.lock:
            execution.stage = node
            if node != "done":
                execution.events.emit(dict(type="stage", node=node))
        self._activity(execution)

    def _timeout(self, execution: _Execution) -> None:
        with self.lock:
            evaluation = self._evaluation.executions.values() if self._evaluation is not None else ()
            if not any(
                current is execution
                for current in (*self._requests.values(), *self._standalone.values(), *evaluation)
            ):
                return
            execution.timed_out = True
            execution.cancel.set()
            if execution.turn_id is None:
                return
            failure = _failure(execution, TimeoutError("timeout"), "timeout")
            failure.update(exception="-", at="-")
            execution.failure = failure
            store = self._store()
            try:
                with store.batch() as conn:
                    persistence.fail_turn(
                        conn, execution.turn_id, "timeout", tokens=execution.tokens(), failure=failure
                    )
                    self._save_events(conn, execution, "failed", "timeout", failure=failure)
            finally:
                store.close()

    def _recorder(self, execution: _Execution, deps: Deps, history: Sequence[Turn]) -> trace.Recorder:
        mode = trace.mode(load_trace_enabled(self.config))
        path: Path | None = None
        if execution.turn_id is not None:
            path = trace.turn_path(self.data_dir, execution.turn_id)
        elif isinstance(key := getattr(history, "trace_key", None), str):
            path = trace.eval_path(self.data_dir, key)
            # 평가 실행은 문항이 수백 개라 설정과 상관없이 실패한 문항만 남긴다(환경 변수가 있으면 그 값).
            mode = trace.env_mode() or "failed"
        secrets = getattr(deps.llm, "secret_values", None)
        return trace.Recorder(path, mode, secrets=secrets() if callable(secrets) else ())

    def _stage_summary(self) -> dict[str, Any]:
        stages: dict[str, Any] = {}
        for stage in AGENT_STAGES:
            try:
                value, endpoint = qa_route(self.config, stage)
            except (KeyError, OSError, TypeError, ValueError):
                continue
            stages[stage] = dict(
                endpoint=endpoint.name,
                model=value.model,
                num_ctx=value.num_ctx,
                thinking=value.thinking,
                tool_mode=value.tool_mode,
            )
        return stages

    @staticmethod
    def _end_entry(
        execution: _Execution,
        status: str,
        *,
        error: str | None = None,
        failure: dict[str, Any] | None = None,
        result: RunResult | None = None,
    ) -> dict[str, Any]:
        tokens = execution.tokens().as_dict()
        entry: dict[str, Any] = dict(
            status=status,
            error=error,
            failure=failure,
            seconds=round(monotonic() - execution.started, 3),
            tokens=tokens,
        )
        if result is not None:
            entry.update(
                main_calls=result.main_calls,
                model_calls=result.llm_calls,
                answer_chars=len(result.answer.answer_md),
            )
        return entry

    def _execute(
        self,
        execution: _Execution,
        store: Store,
        question: str,
        history: Sequence[Turn],
        *,
        summary: str = "",
        summary_upto_seq: int = 0,
        mode_before: str | None = None,
        previous_answer: str = "",
        server_wait_thread: Thread | None = None,
        dialogue: Dialogue | None = None,
        on_messages: Callable[[list[BaseMessage], list[list[int]], dict[str, Any]], None] | None = None,
        on_measurement: Callable[[Measurement], None] | None = None,
        on_compaction: Callable[[Compaction, list[BaseMessage]], None] | None = None,
        compaction_source: Callable[[Deps], list[BaseMessage]] | None = None,
        limit_overrides: Mapping[str, Any] | None = None,
    ) -> RunResult:
        self._check(execution)
        limits = load_limits(self.config)
        if limit_overrides:
            limits = replace(limits, **limit_overrides)
        parallel = limits.parallel_subagents == "auto" and self.parallel_allowed()
        own_wait_context = parallel and server_wait_thread is None
        wait_owner = current_thread() if own_wait_context else server_wait_thread

        def budget_clock() -> float:
            # 타이머도 질문 스레드가 기록한 429 대기를 읽어야 한다.
            return monotonic() - PROCESS_RATE_LIMITER.server_delay(thread=wait_owner)

        budget = Budget(limits.max_calls, limits.time_limit_s, clock=budget_clock)
        timers: list[Timer] = []
        finished = Event()

        def arm() -> None:
            # 서버 429로 기다린 시간은 예산에서 빠지므로 남은 시간을 다시 재서 타이머를 다시 건다.
            if finished.is_set():
                return
            left = budget.time_left(final=True)
            if left <= 0:
                self._timeout(execution)
                return
            timer = Timer(left, arm, args=())
            timer.daemon = True
            with self.lock:
                if finished.is_set() or execution.cancel.is_set():
                    return
                timers[:] = [timer]
            timer.start()

        timers.append(Timer(limits.time_limit_s + FINAL_GRACE_S, arm, args=()))
        timers[0].daemon = True
        timers[0].start()
        cancel_token = question_cancelled.set(execution.cancel.is_set)
        try:
            self._activity(execution)
            deps = self.deps_factory(store)
            if execution.turn_id is not None:
                deps = replace(
                    deps,
                    activity=execution.events.emit,
                    observe_activity_mails=execution.events.observe_mails,
                )
            disabled = {
                stage: sorted(names) for stage, names in sorted(deps.tools.tools_off.items()) if names
            }
            if deps.tools.skills_off:
                disabled["skills"] = sorted(deps.tools.skills_off)
            with self.lock:
                self._check(execution)
                if disabled and execution.turn_id is not None:
                    with closing(self._store()) as chat, chat.batch() as conn:
                        persistence.save_process(conn, execution.turn_id, {"disabled": disabled})
                execution.usage, execution.baseline = deps.llm.usage, deps.llm.usage()
            recorder = execution.recorder = self._recorder(execution, deps, history)
            recorder.record(
                dict(
                    kind="turn_start",
                    span="turn",
                    parent=None,
                    turn_id=execution.turn_id,
                    question=question,
                    followup=bool(history) or bool(dialogue is not None and dialogue.messages),
                    limits=asdict(limits),
                    stages=self._stage_summary(),
                    mode=recorder.mode,
                )
            )

            def detail(value: dict[str, Any]) -> None:
                if recorder.writing and value.get("kind") == "model" and value.get("phase") == "end":
                    # 게이트웨이가 붙이는 단계 시스템 프롬프트도 보낸 그대로 보이게 앞에 둔다.
                    source = value["input"]
                    prompt = qa_route(self.config, value["stage"])[0].system_prompt
                    messages = source["messages"]
                    if value["stage"] == "qa_main" and messages and messages[0]["type"] == "system":
                        prompt = "\n\n".join(filter(None, (prompt, messages[0]["content"])))
                        messages = messages[1:]
                    if prompt:
                        value = {
                            **value,
                            "input": {**source, "messages": [SystemMessage(prompt).model_dump(), *messages]},
                        }
                recorder.record(value)

            def observe_context(ctx: MainContext) -> None:
                with self.lock:
                    execution.context = ctx

            def observe_measurement(value: Measurement) -> None:
                with self.lock:
                    if on_measurement is not None:
                        on_measurement(replace(value, model=value.model or self._context_config(deps).model))
                    elif dialogue is not None:
                        dialogue.measurement = value

            messages, visible = dialogue.request(deps.read) if dialogue is not None else (None, None)

            def remember(messages: list[BaseMessage], mail_ids: list[list[int]]) -> None:
                if dialogue is not None and execution.ledger is not None:
                    state = execution.ledger.dump()
                    if on_messages is not None:
                        on_messages(messages, mail_ids, state)
                    else:
                        dialogue.append(messages, mail_ids)
                        dialogue.ledger_state = state
                if deps.activity is not None:
                    for message in messages:
                        skill = message.response_metadata.get(SKILL_KEY)
                        if isinstance(message, HumanMessage) and skill:
                            deps.activity(dict(type="skill_activated", name=skill[0], invocation="manual"))

            def remember_compaction(record: Compaction, replacement: list[BaseMessage]) -> None:
                if on_compaction is not None:
                    on_compaction(record, replacement)
                elif dialogue is not None:
                    dialogue.compact(replacement)
                    if dialogue.measurement is not None:
                        dialogue.measurement = replace(dialogue.measurement, valid=False)
                    dialogue.compactions.append(record)

            def source() -> list[BaseMessage]:
                if compaction_source is not None:
                    return compaction_source(deps)
                if dialogue is None:
                    raise RuntimeError("missing_dialogue")
                return dialogue.request(deps.read)[0]

            with parallel_evaluation_calls() if own_wait_context else nullcontext():
                result = run(
                    question,
                    history,
                    deps=deps,
                    budget=budget,
                    check_cancel=lambda: self._check(execution),
                    progress=lambda node: self._progress(execution, node),
                    trace=detail,
                    event=execution.events.emit,
                    observe_ledger=lambda ledger: setattr(execution, "ledger", ledger),
                    observe_context=observe_context,
                    observe_measurement=observe_measurement,
                    summary=summary,
                    summary_upto_seq=summary_upto_seq,
                    evidence_mode=limits.evidence_mode,
                    parallel=parallel,
                    transcript=messages,
                    ledger_state=dialogue.ledger_state if dialogue is not None else None,
                    last_date=dialogue.last_date if dialogue is not None else None,
                    visible_mails=visible,
                    start_number=dialogue.start_number if dialogue is not None else 1,
                    on_messages=remember,
                    turn_id=execution.turn_id or len(history) + 1,
                    measurement=dialogue.measurement if dialogue is not None else None,
                    auto_compact=limits.auto_compact,
                    auto_compact_pct=limits.auto_compact_pct,
                    skill_names=dialogue.skill_names if dialogue is not None else (),
                    on_compaction=remember_compaction,
                    compaction_source=source if dialogue is not None else None,
                    native_compact=self.native_style(),
                    mode_before=mode_before,
                    previous_answer=previous_answer,
                )
            self._check(execution)
            # 제외·삭제가 실행 중에 일어나도 현재 읽기 경계를 다시 통과해야 한다.
            if set(result.answer.mail_ids) - {r.mail_id for r in deps.read.rows(result.answer.mail_ids)}:
                raise SourceGone()
            process = {**result.process, "disabled": disabled} if disabled else result.process
            done = replace(result, process=process, tokens=execution.tokens())
            if execution.turn_id is None and execution.recorder is not None:
                end = self._end_entry(execution, "done", result=done)
                kept = execution.recorder.finish(end, failed=False)
                self._note_trace(execution.recorder.size if kept is not None else 0)
            return done
        except InterruptedError as exc:
            if execution.timed_out and execution.turn_id is None:
                # 평가 문항의 강제 종료: 중지가 아니라 시간 한도다. 멈춘 자리를 위치로 남긴다.
                limit = TimeoutError("timeout").with_traceback(exc.__traceback__)
                self._fail_detached(execution, limit)
                raise limit from None
            if execution.turn_id is None and execution.recorder is not None:
                kept = execution.recorder.finish(self._end_entry(execution, "stopped"), failed=False)
                self._note_trace(execution.recorder.size if kept is not None else 0)
            raise
        except Exception as exc:
            self._fail_detached(execution, exc)
            raise
        finally:
            question_cancelled.reset(cancel_token)
            with self.lock:
                finished.set()
                for timer in timers:
                    timer.cancel()

    def _fail_detached(self, execution: _Execution, exc: Exception) -> None:
        """턴 밖 실행(평가·실험)의 실패 원인을 예외에 붙이고, 상세 기록을 실패로 닫는다."""
        code = "source_gone" if isinstance(exc, SourceGone) else error_code(exc)
        failure = _failure(execution, exc, code)
        exc.qa_failure = failure  # type: ignore[attr-defined]
        failed_recorder = execution.recorder
        if failed_recorder is None:
            return
        failed_recorder.record(
            dict(
                kind="error",
                span=failure["span"] or "turn",
                exception=type(exc).__name__,
                message=str(exc)[:2000],
                traceback="".join(traceback.format_exception(exc)),
                recovered=False,
            )
        )
        if execution.turn_id is None:
            path = failed_recorder.finish(
                self._end_entry(execution, "failed", error=code, failure=failure), failed=True
            )
            if path is not None:
                exc.qa_trace = str(path)  # type: ignore[attr-defined]
            self._note_trace(failed_recorder.size if path is not None else 0)

    def _worker(self, execution: _Execution) -> None:
        tid = execution.turn_id
        if tid is None:
            return
        store = self._store()
        mail_store = Store(self.data_dir, config=self.config)
        transcript = Transcript()
        boundary: tuple[QaReadPort, set[int]] | None = None
        try:
            conn = store.reader()
            try:
                turn = persistence.get_turn(conn, tid)
                if turn is None:
                    return
                cid = turn["conversation_id"]
                previous = persistence.last_done_turn(conn, cid, before_seq=turn["seq"])
                dialogue = transcript.dialogue(conn, cid)
                dialogue.measurement = persistence.load_measurement(conn, cid)
                history = (
                    persistence.previous_turns(conn, cid, before_seq=turn["seq"])
                    if not dialogue.messages
                    else []
                )
                legacy = (
                    conn.execute(
                        "SELECT summary,summary_upto_seq FROM qa_conversation WHERE id=?", (cid,)
                    ).fetchone()
                    if not dialogue.messages
                    else None
                )
            finally:
                conn.close()
            mail_reader = self._read_mail()
            mail_store.on_close(mail_reader.close)

            def remember(
                messages: list[BaseMessage],
                mail_ids: list[list[int]],
                ledger_state: dict[str, Any],
            ) -> None:
                with self.lock:
                    self._check(execution)
                    with store.batch() as conn:
                        found = conn.execute(
                            "SELECT 1 FROM qa_turn WHERE id=? AND status='running'", (tid,)
                        ).fetchone()
                        if found is None:
                            raise InterruptedError("stopped")
                        # 삭제 사건이 먼저 반영돼도 삭제된 메일의 글을 뒤늦게 저장하지 않는다.
                        linked = {mid for ids in mail_ids for mid in ids if mid > 0}
                        if execution.ledger is not None:
                            linked.update(execution.ledger.current_mail_ids)
                        linked.update(execution.events.mail_ids)
                        if any(not _mail_exists(mail_reader, mid) for mid in linked):
                            raise SourceGone()
                        transcript.append(conn, cid, tid, messages, mail_ids, ledger_state=ledger_state)

            def measured(value: Measurement) -> None:
                with store.batch() as conn:
                    if conn.execute("SELECT 1 FROM qa_conversation WHERE id=?", (cid,)).fetchone():
                        persistence.save_measurement(conn, cid, value)

            def compact_source(deps: Deps) -> list[BaseMessage]:
                nonlocal boundary
                with closing(store.reader()) as conn:
                    source = transcript.dialogue(conn, cid)
                messages, visible = source.request(deps.read)
                boundary = deps.read, visible
                if execution.ledger is not None:
                    execution.ledger.restrict(visible)
                return messages

            def save_compaction(record: Compaction, messages: list[BaseMessage]) -> None:
                with self.lock, store.batch() as conn:
                    self._check(execution)
                    if not conn.execute(
                        "SELECT 1 FROM qa_turn WHERE id=? AND status='running'", (tid,)
                    ).fetchone():
                        raise InterruptedError("stopped")
                    visible = None
                    if boundary is not None:
                        read, visible = boundary
                        _check_visibility(read, visible)
                    transcript.replace_with_summary(
                        conn,
                        cid,
                        messages[0],
                        None,
                        following=messages[1:],
                        turn_id=tid,
                        visible_mails=visible,
                    )
                    persistence.record_compaction(conn, cid, tid, record)

            result = self._execute(
                execution,
                mail_store,
                turn["question"],
                history,
                summary=legacy["summary"] if legacy is not None else "",
                summary_upto_seq=legacy["summary_upto_seq"] if legacy is not None else 0,
                mode_before=previous["process"].get("mode") if previous is not None else None,
                previous_answer=(previous["answer_md"] or "")[:PREVIOUS_ANSWER_CHARS]
                if previous is not None
                else "",
                dialogue=dialogue,
                on_messages=remember,
                on_measurement=measured,
                on_compaction=save_compaction,
                compaction_source=compact_source,
                server_wait_thread=current_thread() if execution.remote else None,
            )
            with self.lock:
                self._check(execution)
                with closing(self._read_mail()) as mail, store.batch() as conn:

                    def exists(mid: int) -> bool:
                        return _mail_exists(mail, mid)

                    sources = execution.ledger.current_mail_ids if execution.ledger is not None else ()
                    if not persistence.save_observed_sources(
                        conn, tid, execution.events.mail_ids.union(sources), mail_exists=exists
                    ):
                        execution.failure = Failure(
                            "turn.source_gone", "source_gone", cause="출처 메일 없음"
                        ).as_dict()
                        persistence.fail_turn(
                            conn, tid, "source_gone", tokens=execution.tokens(), failure=execution.failure
                        )
                        self._save_events(conn, execution, "failed", "source_gone", failure=execution.failure)
                    else:
                        saved = persistence.finish_turn(
                            conn,
                            tid,
                            result.answer,
                            mail_exists=exists,
                            process={**result.process, **execution.events.record()},
                            main_calls=result.main_calls,
                            llm_calls=result.llm_calls,
                            research_count=result.research_count,
                            tokens=result.tokens,
                        )
                        if saved:
                            self._save_events(conn, execution, "done", process=result.process)
        except InterruptedError:
            pass
        except Exception as exc:
            code = "source_gone" if isinstance(exc, SourceGone) else error_code(exc)
            detail = exc.reason if isinstance(exc, VerifyFailed) and exc.reason else None
            failed = failure_of(exc) or _failure(execution, exc, code)
            execution.failure = failed
            # 메시지에는 질문·메일 내용이 섞일 수 있어 종류와 위치만 남긴다(SECURITY.md).
            # server.log의 SafeFormatter는 메시지를 버리고 정해진 항목만 쓰므로 항목으로 넘긴다.
            failure = {
                "turn_id": tid,
                "category": code,
                "code": failed["code"],
                "stage": failed["stage"] or "-",
                "span": failed["span"] or "-",
                "exception_type": type(exc).__name__,
                "causes": _failure_causes(exc),
                "stack_summary": _failure_location(exc),
                "detail": detail or "-",
            }
            logger.warning(
                "qa_turn_failed turn_id=%(turn_id)d error=%(category)s code=%(code)s stage=%(stage)s "
                "span=%(span)s exception=%(exception_type)s causes=%(causes)s at=%(stack_summary)s "
                "detail=%(detail)s",
                failure,
                extra={"safe_event": "qa_turn_failed", **failure},
            )
            if execution.recorder is not None and failure_of(exc) is None:
                try:
                    execution.recorder.record(
                        dict(
                            kind="error",
                            span="turn",
                            exception=type(exc).__name__,
                            message=str(exc)[:2000],
                            traceback="".join(traceback.format_exception(exc)),
                            recovered=False,
                        )
                    )
                except OSError:
                    logger.warning("qa_trace_not_saved turn_id=%d", tid)
            try:
                with store.batch() as conn:
                    persistence.fail_turn(conn, tid, code, tokens=execution.tokens(), failure=failed)
                    self._save_events(conn, execution, "failed", code, detail=detail, failure=failed)
            except Exception as error:  # 끝 기록 실패도 턴을 끝내야 스트림이 닫힌다
                logger.warning("qa_turn_end_not_saved turn_id=%d exception=%s", tid, type(error).__name__)
        finally:
            try:
                with self.lock, store.batch() as conn:
                    turn = persistence.get_turn(conn, tid)
                    if turn is not None and turn["status"] != "running":
                        if not execution.events.finished:
                            self._save_events(
                                conn, execution, turn["status"], turn.get("error"), failure=execution.failure
                            )
                        # 중지·시간 초과 뒤에 끝난 호출의 토큰과 문맥까지 끝난 턴에 맞춘다.
                        if execution.usage is not None:
                            persistence.save_tokens(conn, tid, execution.tokens())
                        if execution.context is not None:
                            persistence.save_context(conn, tid, execution.context)
            except Exception:
                logger.warning("qa_turn_tokens_not_saved turn_id=%d", tid)
            if not execution.events.finished:
                self._close_failed(execution, tid, store)
            self._finish_trace(execution, tid, store)
            store.close()
            mail_store.close()
            # 내용·예외 메시지·도구 인자를 로그에 전달하지 않는다.
            logger.info("qa_turn_finished turn_id=%d seconds=%.3f", tid, monotonic() - execution.started)

    @contextmanager
    def reserve_evaluation(self, *, parallel: bool = False) -> Iterator[bool]:
        """평가의 중지를 관리하고, 로컬 평가에는 단독 실행권을 준다."""
        owner = get_ident()
        with self.lock:
            self._check_open()
            routes = remote_routes(self.config)
            if self._evaluation is not None or not self._can_run_evaluation(routes is not None):
                raise Busy()
            self._evaluation = _Evaluation(owner, routes, parallel)
        try:
            yield routes is None
        finally:
            with self.lock:
                self.stop_evaluation()
                if self._evaluation is not None:
                    self._evaluation.closing = True
                self._reap_evaluation()
                self._dispatch()

    def _reap_evaluation(self) -> None:
        evaluation = self._evaluation
        if evaluation is not None and evaluation.closing and not evaluation.executions:
            self._evaluation = None

    def _can_run_evaluation(self, remote: bool) -> bool:
        if not remote:
            return not (self._requests or self._standalone or self._evaluation)
        return not (
            (self._evaluation is not None and not self._evaluation.remote)
            or any(not item.remote for item in self._standalone.values())
            or any(not item.remote for item in self._requests.values() if item.thread is not None)
        )

    def evaluation_activity(self) -> None:
        with self.lock:
            if self._evaluation is not None and not self._evaluation.remote:
                self.activity()

    def stop_evaluation(self) -> None:
        with self.lock:
            if self._evaluation is not None:
                self._evaluation.stopped = True
                for execution in self._evaluation.executions.values():
                    execution.cancel.set()

    def run_once(self, question: str, history: Sequence[Turn] = ()) -> RunResult:
        return self._run_once(
            lambda execution, store, thread: self._execute(
                execution,
                store,
                question,
                history,
                server_wait_thread=thread,
                dialogue=getattr(history, "dialogue", None),
                limit_overrides=getattr(history, "limits", None),
            )
        )

    def run_with_deps[T](self, task: Callable[[Deps, Budget, Callable[[], None]], T]) -> T:
        """메인 그래프 없이 실행하는 평가 문항에도 실행권과 질문 시간 예산을 준다."""

        def execute(execution: _Execution, store: Store, thread: Thread | None) -> T:
            self._check(execution)
            limits = load_limits(self.config)
            budget = Budget(
                limits.max_calls,
                limits.time_limit_s,
                clock=lambda: monotonic() - PROCESS_RATE_LIMITER.server_delay(thread=thread),
            )
            token = question_cancelled.set(execution.cancel.is_set)
            try:
                self._activity(execution)
                deps = self.deps_factory(store)
                execution.usage, execution.baseline = deps.llm.usage, deps.llm.usage()
                return task(deps, budget, lambda: self._check(execution))
            finally:
                question_cancelled.reset(token)

        return self._run_once(execute)

    def _run_once[T](self, execute: Callable[[_Execution, Store, Thread | None], T]) -> T:
        owner = get_ident()
        with self.lock:
            self._check_open()
            evaluation = self._evaluation
            if evaluation is not None and (evaluation.parallel or evaluation.owner == owner):
                if evaluation.stopped:
                    raise InterruptedError("stopped")
                routes = evaluation.routes
                executions = evaluation.executions
                thread_budget = evaluation.remote or evaluation.parallel
            else:
                routes = remote_routes(self.config)
                if not self._can_run_evaluation(routes is not None):
                    raise Busy()
                executions = self._standalone
                thread_budget = routes is not None
            # 문항마다 새 실행 상태를 쓴다. 한 문항의 시간 초과가 다음 문항을 중지시키지 않는다.
            if owner in executions:
                raise Busy()
            execution = executions[owner] = _Execution(None, routes=routes)
        try:
            store = Store(self.data_dir, config=self.config)
            try:
                with (
                    use_remote_routes(routes),
                    parallel_evaluation_calls() if thread_budget else nullcontext() as owner_thread,
                ):
                    return execute(execution, store, owner_thread)
            finally:
                store.close()
        except Exception as exc:
            # 평가가 실패한 문항의 비용도 합칠 수 있게 그때까지의 누적을 붙인다.
            exc.qa_tokens = execution.tokens()  # type: ignore[attr-defined]
            raise
        finally:
            with self.lock:
                executions.pop(owner)
                self._reap_evaluation()
                self._dispatch()

    def _close_failed(self, execution: _Execution, tid: int, store: Store) -> None:
        """끝 기록이 실패해 end 사건이 없을 때: 최소 end 사건을 남기고 턴을 실패로 닫는다.

        화면 스트림은 end 사건이나 끝난 상태를 보고 닫힌다. 둘 다 없으면 실행이 끝나도
        스트림이 영원히 기다린다.
        """
        failure = Failure("internal.exception", "internal", cause="종료 기록 실패").as_dict()
        execution.failure = failure
        execution.events.close_failed(failure)
        try:
            with store.batch() as conn:
                persistence.fail_turn(conn, tid, "internal", tokens=execution.tokens(), failure=failure)
                turn = persistence.get_turn(conn, tid)
                process = turn["process"] if turn else {}
                persistence.save_process(conn, tid, {**process, **execution.events.record()})
        except Exception as error:  # DB까지 막히면 다음 서버 시작의 중단 처리가 닫는다
            logger.warning("qa_turn_close_not_saved turn_id=%d exception=%s", tid, type(error).__name__)

    def _finish_trace(self, execution: _Execution, tid: int, store: Store) -> None:
        """턴 기록의 끝 줄. 출처 메일이 사라진 턴은 기록을 지운다(사라진 메일의 글이 남지 않게)."""
        recorder = execution.recorder
        if recorder is None:
            return
        try:
            with closing(store.reader()) as conn:
                turn = persistence.get_turn(conn, tid)
            status = turn["status"] if turn is not None else "failed"
            error = turn.get("error") if turn is not None else None
            failure = (turn.get("failure") if turn is not None else None) or execution.failure
            entry = self._end_entry(execution, status, error=error, failure=failure)
            if turn is not None:
                entry.update(
                    main_calls=turn.get("main_calls"),
                    model_calls=turn.get("llm_calls"),
                    answer_chars=len(turn.get("answer_md") or ""),
                )
            kept = recorder.finish(entry, failed=status == "failed")
            if turn is None or error == "source_gone":
                trace.remove(self.data_dir, [tid])
                kept = None
        except Exception:
            logger.warning("qa_trace_not_saved turn_id=%d", tid)
            return
        self._note_trace(recorder.size if kept is not None else 0)

    def _save_events(
        self,
        conn: Any,
        execution: _Execution,
        status: str,
        error: str | None = None,
        *,
        process: dict[str, Any] | None = None,
        detail: str | None = None,
        failure: dict[str, Any] | None = None,
    ) -> None:
        observed_mails = execution.events.stop_recording()
        missing_sources = False
        if execution.turn_id is not None:
            sources = execution.ledger.current_mail_ids if execution.ledger is not None else ()
            with closing(self._read_mail()) as mail:
                found = persistence.save_observed_sources(
                    conn,
                    execution.turn_id,
                    observed_mails.union(sources),
                    mail_exists=lambda mid: _mail_exists(mail, mid),
                )
            if not found or error == "source_gone":
                missing_sources = True
                status, error = "failed", "source_gone"
                persistence.invalidate_source(conn, execution.turn_id)
                execution.events.redact()
        if error == "source_gone" and (failure is None or failure.get("code") != "turn.source_gone"):
            failure = Failure("turn.source_gone", "source_gone", cause="출처 메일 없음").as_dict()
            execution.failure = failure
            if execution.turn_id is not None:
                persistence.save_failure(conn, execution.turn_id, failure)
        execution.events.end(status, error, detail, failure)
        if execution.turn_id is not None:
            if process is None:
                turn = persistence.get_turn(conn, execution.turn_id)
                process = turn["process"] if turn else {}
            if missing_sources:
                process = {**process, "removed": []}
            snapshot = execution.events.record()
            persistence.save_process(conn, execution.turn_id, {**process, **snapshot})
            if status != "done" and any(item.get("code") == "compact_failed" for item in snapshot["events"]):
                persistence.save_notices(conn, execution.turn_id, ("compact_failed",))
            if execution.context is not None:
                persistence.save_context(conn, execution.turn_id, execution.context)

    def status(self, turn_id: int, after: int = 0) -> dict[str, Any] | None:
        """턴 상태. `after`는 화면의 사건 커서다. 실행 중이면 합친 조각을 커서 뒤 글만 준다."""
        with self.lock:
            with closing(self._store()) as store, closing(store.reader()) as conn:
                turn = persistence.get_turn(conn, turn_id)
            if turn is None:
                return None
            current = self._requests.get(turn["conversation_id"])
            if current is not None and current.turn_id == turn_id:
                if current.thread is not None and turn["status"] == "running":
                    self._activity(current)
                turn.update(
                    stage=current.stage,
                    elapsed_s=monotonic() - current.started,
                    tokens=current.tokens().as_dict(),
                    **current.events.snapshot(after),
                )
                if current.context is not None:
                    turn["context"] = {"tokens": current.context.tokens, "limit": current.context.limit}
            else:
                started = datetime.fromisoformat(turn["started_at"])
                finished = datetime.fromisoformat(turn["finished_at"]) if turn["finished_at"] else started
                turn.update(stage=turn["status"], elapsed_s=max(0.0, (finished - started).total_seconds()))
        if "events" not in turn:
            parts: dict[str, Any] = {}
            if after > 0:
                with closing(self._store()) as store, closing(store.reader()) as conn:
                    parts = persistence.event_parts(conn, turn_id)
            turn.update(
                events=cursor_events(turn["process"].get("events", []), parts, after),
                truncated=turn["process"].get("truncated", False),
            )
        return turn

    def stop(self, turn_id: int) -> bool:
        with self.lock:
            current = self._turn_request(turn_id)
            with closing(self._store()) as store, store.batch() as conn:
                stopped = persistence.stop_turn(conn, turn_id, tokens=current.tokens() if current else None)
                if stopped and current is not None:
                    current.cancel.set()
                    self._save_events(conn, current, "stopped")
                turn = persistence.get_turn(conn, turn_id) if stopped else None
            if turn is not None and current is not None and current.thread is None:
                del self._requests[turn["conversation_id"]]
                self._dispatch()
            return stopped

    def close(self) -> None:
        with self.lock:
            self._closed = True
            self.stop_evaluation()
            for execution in self._standalone.values():
                execution.cancel.set()
            requests = list(self._requests.items())
            for conversation_id, execution in requests:
                execution.cancel.set()
                if execution.turn_id is not None:
                    self.stop(execution.turn_id)
                else:
                    self.stop_compaction(conversation_id)
        deadline = monotonic() + 1
        for _, execution in requests:
            if execution.thread is not None:
                execution.thread.join(timeout=max(0.0, deadline - monotonic()))


class SourceGone(RuntimeError):
    pass


def _check_visibility(read: QaReadPort, visible: set[int]) -> None:
    if visible and visible - {row.mail_id for row in read.rows(sorted(visible))}:
        raise SourceGone()
