"""서버 소유 단일 실행 관리자. 대기 중에는 쓰기 연결의 트랜잭션을 열지 않는다."""

import logging
import sqlite3
from collections.abc import Callable, Iterator, Sequence
from contextlib import closing, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from threading import Event, RLock, Thread, Timer, current_thread, get_ident
from time import monotonic
from typing import Any

from langchain_core.messages import BaseMessage, SystemMessage

from mailmgr.core.config import ConfigStore, default_config_store
from mailmgr.core.llm.config import load_stage
from mailmgr.core.llm.gateway import BudgetExhausted, LlmUnavailable, parallel_evaluation_calls
from mailmgr.core.llm.rate_limit import PROCESS_RATE_LIMITER, RateLimited
from mailmgr.core.llm.tools import ToolsUnsupported
from mailmgr.core.store import Store, connect
from mailmgr.core.store.db import DB_FILE
from mailmgr.features.qa import store as persistence
from mailmgr.features.qa import trace
from mailmgr.features.qa.domain.context import Turn
from mailmgr.features.qa.domain.ledger import Ledger
from mailmgr.features.qa.domain.limits import FINAL_GRACE_S, Budget
from mailmgr.features.qa.events import EventBuffer
from mailmgr.features.qa.graph import RunResult, run
from mailmgr.features.qa.ports import Deps, MainContext, TokenUsage
from mailmgr.features.qa.schema import CHAT_DB_FILE
from mailmgr.features.qa.settings import load_limits
from mailmgr.features.qa.transcript import Dialogue, Transcript
from mailmgr.features.qa.verify import VerifyFailed

logger = logging.getLogger(__name__)
question_cancelled: ContextVar[Callable[[], bool] | None] = ContextVar("question_cancelled", default=None)


class Busy(RuntimeError):
    def __init__(self) -> None:
        super().__init__("질문 또는 답변 평가가 실행 중입니다")


@dataclass
class _Execution:
    turn_id: int | None
    started: float = field(default_factory=monotonic)
    cancel: Event = field(default_factory=Event)
    stage: str = "prepare"
    thread: Thread | None = None
    events: EventBuffer = field(default_factory=EventBuffer)
    ledger: Ledger | None = None
    context: MainContext | None = None
    # 이 실행의 LLM 누적을 읽는 함수와 시작 시점 기준값. 같은 LLM 객체를 여러 실행이 써도 차이만 센다.
    usage: Callable[[], TokenUsage] | None = None
    baseline: TokenUsage = field(default_factory=TokenUsage)

    def tokens(self) -> TokenUsage:
        return self.usage() - self.baseline if self.usage is not None else TokenUsage()


def tokens_of(exc: BaseException) -> TokenUsage:
    """run_once가 실패한 실행에 붙여 둔 토큰 누적. 없으면 0이다."""
    value = getattr(exc, "qa_tokens", None)
    return value if isinstance(value, TokenUsage) else TokenUsage()


def error_code(exc: Exception) -> str:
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
        self._active: _Execution | None = None
        self._evaluation_owner: int | None = None
        self._parallel_executions: dict[int, _Execution] | None = None
        self._evaluation_stopped = False
        self._closed = False
        store = self._store()
        try:
            with store.batch() as conn:
                persistence.fail_interrupted(conn)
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
            trace.prune(self.data_dir, {r[0] for r in conn.execute("SELECT id FROM qa_turn")})
        finally:
            conn.close()

    def busy(self) -> bool:
        with self.lock:
            return self._active is not None

    @property
    def running_turn_id(self) -> int | None:
        with self.lock:
            return self._active.turn_id if self._active else None

    def _available(self) -> None:
        if self._closed:
            raise RuntimeError("runner_closed")
        if self._active is not None:
            raise Busy()

    def start(self, conversation_id: int | None, question: str) -> tuple[int, int]:
        with self.lock:
            self._available()
            store = self._store()
            try:
                self._sync_purges(store)
                self._prune(store)
                with store.batch() as conn:
                    cid, tid = persistence.create_turn(conn, question, conversation_id=conversation_id)
            finally:
                store.close()
            self._launch(tid)
            return cid, tid

    def retry(self, turn_id: int) -> tuple[int, int]:
        with self.lock:
            self._available()
            store = self._store()
            try:
                self._sync_purges(store)
                self._prune(store)
                with store.batch() as conn:
                    if not persistence.retry_turn(conn, turn_id):
                        raise ValueError("invalid_retry")
                    turn = persistence.get_turn(conn, turn_id)
                if turn is None:
                    raise KeyError(turn_id)
            finally:
                store.close()
            self._launch(turn_id)
            return int(turn["conversation_id"]), turn_id

    def _launch(self, tid: int) -> None:
        execution = _Execution(tid)
        self._active = execution
        execution.thread = Thread(target=self._worker, args=(execution,), name=f"qa-turn-{tid}", daemon=True)
        execution.thread.start()

    def _check(self, execution: _Execution) -> None:
        if execution.cancel.is_set():
            raise InterruptedError("stopped")

    def _progress(self, execution: _Execution, node: str) -> None:
        self._check(execution)
        with self.lock:
            execution.stage = node
            if node != "done":
                execution.events.emit(dict(type="stage", node=node))
        self.activity()

    def _timeout(self, execution: _Execution) -> None:
        with self.lock:
            if self._active is not execution and (
                self._parallel_executions is None
                or not any(current is execution for current in self._parallel_executions.values())
            ):
                return
            execution.cancel.set()
            if execution.turn_id is None:
                return
            store = self._store()
            try:
                with store.batch() as conn:
                    persistence.fail_turn(conn, execution.turn_id, "timeout", tokens=execution.tokens())
                    self._save_events(conn, execution, "failed", "timeout")
            finally:
                store.close()

    def _execute(
        self,
        execution: _Execution,
        store: Store,
        question: str,
        history: Sequence[Turn],
        *,
        summary: str = "",
        summary_upto_seq: int = 0,
        server_wait_thread: Thread | None = None,
        dialogue: Dialogue | None = None,
        on_messages: Callable[[list[BaseMessage], list[list[int]], dict[str, Any]], None] | None = None,
    ) -> RunResult:
        self._check(execution)
        limits = load_limits(self.config)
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
            self.activity()
            deps = self.deps_factory(store)
            with self.lock:
                execution.usage, execution.baseline = deps.llm.usage, deps.llm.usage()
            writer = trace.Writer(self.data_dir, execution.turn_id) if execution.turn_id is not None else None

            def detail(value: dict[str, Any]) -> None:
                if writer is None or not trace.enabled() or execution.cancel.is_set():
                    return
                if value.get("kind") == "model":
                    prompt = load_stage(self.config, value["stage"]).system_prompt
                    messages = value["messages"]
                    if value["stage"] == "qa_main" and messages and messages[0]["type"] == "system":
                        prompt = "\n\n".join(filter(None, (prompt, messages[0]["content"])))
                        messages = messages[1:]
                    if prompt:
                        value = {
                            **value,
                            "messages": [SystemMessage(prompt).model_dump(), *messages],
                        }
                writer.write(value)

            def observe_context(ctx: MainContext) -> None:
                with self.lock:
                    execution.context = ctx

            messages, visible = dialogue.request(deps.read) if dialogue is not None else (None, None)

            def remember(messages: list[BaseMessage], mail_ids: list[list[int]]) -> None:
                if dialogue is None or execution.ledger is None:
                    return
                state = execution.ledger.dump()
                if on_messages is not None:
                    on_messages(messages, mail_ids, state)
                else:
                    dialogue.append(messages, mail_ids)
                    dialogue.ledger_state = state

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
                )
            self._check(execution)
            # 제외·삭제가 실행 중에 일어나도 현재 읽기 경계를 다시 통과해야 한다.
            if set(result.answer.mail_ids) - {r.mail_id for r in deps.read.rows(result.answer.mail_ids)}:
                raise SourceGone()
            return replace(result, tokens=execution.tokens())
        finally:
            question_cancelled.reset(cancel_token)
            with self.lock:
                finished.set()
                for timer in timers:
                    timer.cancel()

    def _worker(self, execution: _Execution) -> None:
        tid = execution.turn_id
        if tid is None:
            return
        store = self._store()
        mail_store = Store(self.data_dir, config=self.config)
        transcript = Transcript()
        try:
            conn = store.reader()
            try:
                turn = persistence.get_turn(conn, tid)
                if turn is None:
                    return
                cid = turn["conversation_id"]
                dialogue = transcript.dialogue(conn, cid)
                history = (
                    persistence.previous_turns(conn, cid, before_seq=turn["seq"])
                    if not dialogue.messages
                    else []
                )
                conversation = conn.execute(
                    "SELECT summary,summary_upto_seq FROM qa_conversation WHERE id=?", (cid,)
                ).fetchone()
            finally:
                conn.close()
            if conversation is None:
                return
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
                        if any(not _mail_exists(mail_reader, mid) for mid in linked):
                            raise SourceGone()
                        transcript.append(conn, cid, tid, messages, mail_ids, ledger_state=ledger_state)

            result = self._execute(
                execution,
                mail_store,
                turn["question"],
                history,
                summary=conversation["summary"],
                summary_upto_seq=conversation["summary_upto_seq"],
                dialogue=dialogue,
                on_messages=remember,
            )
            with self.lock:
                self._check(execution)
                with closing(self._read_mail()) as mail, store.batch() as conn:

                    def exists(mid: int) -> bool:
                        return _mail_exists(mail, mid)

                    sources = execution.ledger.current_mail_ids if execution.ledger is not None else ()
                    if not persistence.save_observed_sources(conn, tid, sources, mail_exists=exists):
                        persistence.fail_turn(conn, tid, "source_gone", tokens=execution.tokens())
                        self._save_events(conn, execution, "failed", "source_gone")
                    else:
                        saved = persistence.finish_turn(
                            conn,
                            tid,
                            result.answer,
                            mail_exists=exists,
                            process={**result.process, **execution.events.snapshot()},
                            main_calls=result.main_calls,
                            llm_calls=result.llm_calls,
                            research_count=result.research_count,
                            tokens=result.tokens,
                        )
                        if saved:
                            persistence.save_summary(
                                conn, turn["conversation_id"], result.summary, result.summary_upto_seq
                            )
                            self._save_events(conn, execution, "done", process=result.process)
        except InterruptedError:
            pass
        except Exception as exc:
            with store.batch() as conn:
                persistence.fail_turn(
                    conn,
                    tid,
                    "source_gone" if isinstance(exc, SourceGone) else error_code(exc),
                    tokens=execution.tokens(),
                )
                self._save_events(
                    conn,
                    execution,
                    "failed",
                    "source_gone" if isinstance(exc, SourceGone) else error_code(exc),
                )
        finally:
            try:
                with self.lock, store.batch() as conn:
                    turn = persistence.get_turn(conn, tid)
                    if turn is not None and turn["status"] != "running":
                        if not execution.events.finished:
                            self._save_events(conn, execution, turn["status"], turn.get("error"))
                        # 중지·시간 초과 뒤에 끝난 호출의 토큰과 문맥까지 끝난 턴에 맞춘다.
                        if execution.usage is not None:
                            persistence.save_tokens(conn, tid, execution.tokens())
                        if execution.context is not None:
                            persistence.save_context(conn, tid, execution.context)
            except Exception:
                logger.warning("qa_turn_tokens_not_saved turn_id=%d", tid)
            store.close()
            mail_store.close()
            with self.lock:
                if self._active is execution:
                    self._active = None
            # 내용·예외·도구 인자를 로그에 전달하지 않는다.
            logger.info("qa_turn_finished turn_id=%d seconds=%.3f", tid, monotonic() - execution.started)

    @contextmanager
    def reserve_evaluation(self, *, parallel: bool = False) -> Iterator[None]:
        """평가가 실행권을 유지한다. CLI 병렬 평가에서만 작업 스레드의 run_once를 허용한다."""
        owner = get_ident()
        with self.lock:
            self._available()
            self._active = _Execution(None)
            self._evaluation_owner = owner
            self._parallel_executions = {} if parallel else None
            self._evaluation_stopped = False
        try:
            yield
        finally:
            with self.lock:
                if self._evaluation_owner == owner:
                    if self._parallel_executions is not None:
                        for execution in self._parallel_executions.values():
                            execution.cancel.set()
                        self._parallel_executions = None
                    self._active = None
                    self._evaluation_owner = None

    def stop_evaluation(self) -> None:
        with self.lock:
            if self._evaluation_owner is not None and self._active is not None:
                self._evaluation_stopped = True
                self._active.cancel.set()
                if self._parallel_executions is not None:
                    for execution in self._parallel_executions.values():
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
                self.activity()
                deps = self.deps_factory(store)
                execution.usage, execution.baseline = deps.llm.usage, deps.llm.usage()
                return task(deps, budget, lambda: self._check(execution))
            finally:
                question_cancelled.reset(token)

        return self._run_once(execute)

    def _run_once[T](self, execute: Callable[[_Execution, Store, Thread | None], T]) -> T:
        owner = get_ident()
        with self.lock:
            parallel = self._parallel_executions
            reserved = parallel is not None or self._evaluation_owner == owner
            if reserved:
                if self._evaluation_stopped:
                    raise InterruptedError("stopped")
            else:
                self._available()
            # 문항마다 새 실행 상태를 쓴다. 한 문항의 시간 초과가 다음 문항을 중지시키지 않는다.
            execution = _Execution(None)
            if parallel is not None:
                if owner in parallel:
                    raise Busy()
                parallel[owner] = execution
            else:
                self._active = execution
        try:
            store = Store(self.data_dir, config=self.config)
            try:
                with parallel_evaluation_calls() if parallel is not None else nullcontext() as owner_thread:
                    return execute(execution, store, owner_thread)
            finally:
                store.close()
        except Exception as exc:
            # 평가가 실패한 문항의 비용도 합칠 수 있게 그때까지의 누적을 붙인다.
            exc.qa_tokens = execution.tokens()  # type: ignore[attr-defined]
            raise
        finally:
            with self.lock:
                if parallel is not None:
                    parallel.pop(owner)
                elif not reserved and self._active is execution:
                    self._active = None

    def _save_events(
        self,
        conn: Any,
        execution: _Execution,
        status: str,
        error: str | None = None,
        *,
        process: dict[str, Any] | None = None,
    ) -> None:
        missing_sources = False
        if execution.turn_id is not None:
            sources = execution.ledger.current_mail_ids if execution.ledger is not None else ()
            with closing(self._read_mail()) as mail:
                found = persistence.save_observed_sources(
                    conn, execution.turn_id, sources, mail_exists=lambda mid: _mail_exists(mail, mid)
                )
            if not found or error == "source_gone":
                missing_sources = True
                status, error = "failed", "source_gone"
                persistence.invalidate_source(conn, execution.turn_id)
                execution.events.redact()
                if process is not None:
                    process = {**process, "removed": []}
        execution.events.end(status, error)
        if execution.turn_id is not None:
            if process is None:
                turn = persistence.get_turn(conn, execution.turn_id)
                process = turn["process"] if turn else {}
            if missing_sources:
                process = {**process, "removed": []}
                execution.events.redact()
            persistence.save_process(conn, execution.turn_id, {**process, **execution.events.snapshot()})
            if execution.context is not None:
                persistence.save_context(conn, execution.turn_id, execution.context)

    def status(self, turn_id: int) -> dict[str, Any] | None:
        self.activity()
        store = self._store()
        try:
            conn = store.reader()
            try:
                turn = persistence.get_turn(conn, turn_id)
            finally:
                conn.close()
        finally:
            store.close()
        if turn is None:
            return None
        with self.lock:
            current = self._active
            if current is not None and current.turn_id == turn_id:
                turn.update(
                    stage=current.stage,
                    elapsed_s=monotonic() - current.started,
                    tokens=current.tokens().as_dict(),
                    **current.events.snapshot(),
                )
                if current.context is not None:
                    turn["context"] = {"tokens": current.context.tokens, "limit": current.context.limit}
            else:
                started = datetime.fromisoformat(turn["started_at"])
                finished = datetime.fromisoformat(turn["finished_at"]) if turn["finished_at"] else started
                turn.update(stage=turn["status"], elapsed_s=max(0.0, (finished - started).total_seconds()))
        if "events" not in turn:
            turn.update(
                events=turn["process"].get("events", []), truncated=turn["process"].get("truncated", False)
            )
        return turn

    def stop(self, turn_id: int) -> bool:
        with self.lock:
            current = self._active
            tokens = None
            if current is not None and current.turn_id == turn_id:
                current.cancel.set()
                tokens = current.tokens()
            store = self._store()
            try:
                with store.batch() as conn:
                    stopped = persistence.stop_turn(conn, turn_id, tokens=tokens)
                    if stopped and current is not None and current.turn_id == turn_id:
                        self._save_events(conn, current, "stopped")
                    return stopped
            finally:
                store.close()

    def close(self) -> None:
        with self.lock:
            self._closed = True
            self.stop_evaluation()
            current = self._active
            if current is not None:
                current.cancel.set()
                if current.turn_id is not None:
                    self.stop(current.turn_id)
        if current is not None and current.thread is not None:
            current.thread.join(timeout=1)


class SourceGone(RuntimeError):
    pass
