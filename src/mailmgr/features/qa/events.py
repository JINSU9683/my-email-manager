"""턴의 관찰 사건. 메일 도구 결과와 파일 로그를 받지 않는 메모리 버퍼."""

from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from threading import RLock
from time import monotonic
from typing import Any
from uuid import uuid4

# 메일을 인용할 수 있는 모델 글. 합계 글자 상한과 출처 삭제 비우기를 함께 받는다.
TEXT_EVENTS = frozenset(
    {"draft", "draft_delta", "assistant_delta", "thinking_delta", "assistant_text", "subagent_text"}
)


# 상세 기록의 지금 span(도구 t:…, 서브 에이전트 단계 s:…, 제출 뒤 처리 x:…). 모델 호출의 parent가 된다.
trace_span: ContextVar[str | None] = ContextVar("qa_trace_span", default=None)


@contextmanager
def span_scope(span: str) -> Iterator[None]:
    token = trace_span.set(span)
    try:
        yield
    finally:
        trace_span.reset(token)


def _now() -> str:
    return datetime.now(UTC).isoformat()


def trace_note(trace: Callable[[dict[str, Any]], None] | None, agent: str, name: str, **output: Any) -> None:
    """시간이 들지 않는 서브 에이전트 단계(다시 검색 방법 고르기 등)를 시작·끝 줄로 남긴다."""
    if trace is None:
        return
    base = dict(
        kind="step", span=f"s:{uuid4().hex}", parent=trace_span.get() or "turn", agent=agent, name=name
    )
    now = _now()
    trace(dict(**base, phase="start", started_at=now))
    trace(dict(**base, phase="end", started_at=now, ended_at=now, seconds=0, status="done", output=output))


@contextmanager
def activity_step(
    emit: Callable[[dict[str, Any]], None] | None,
    name: str,
    args: dict[str, Any] | None = None,
    *,
    trace: Callable[[dict[str, Any]], None] | None = None,
    agent: str = "",
) -> Iterator[dict[str, Any]]:
    """브라우저에 작업의 시작과 종료를 알린다. 원문 대신 상태와 건수를 전달한다.

    trace를 주면 상세 기록에 같은 id의 단계(s:id) 시작·끝 줄을 쓴다. 단계 안에서 결과의
    `trace_output`에 넣은 값이 끝 줄의 output이 되며 실행 사건에는 나가지 않는다.
    """
    result: dict[str, Any] = {}
    step_id = uuid4().hex
    base = dict(kind="step", span=f"s:{step_id}", parent=trace_span.get() or "turn", agent=agent, name=name)
    started_at, started = _now(), monotonic()
    if trace is not None:
        trace(dict(**base, phase="start", started_at=started_at, input=args))
    status = "failed"
    try:
        with _activity(emit, step_id, name, args, result), span_scope(f"s:{step_id}"):
            yield result
        status = result.get("status", "done")
    except InterruptedError:
        status = "stopped"
        raise
    finally:
        output = result.pop("trace_output", None)
        if trace is not None:
            trace(
                dict(
                    **base,
                    phase="end",
                    started_at=started_at,
                    ended_at=_now(),
                    seconds=round(monotonic() - started, 3),
                    status=status,
                    input=args,
                    output=output,
                )
            )


@contextmanager
def _activity(
    emit: Callable[[dict[str, Any]], None] | None,
    step_id: str,
    name: str,
    args: dict[str, Any] | None,
    result: dict[str, Any],
) -> Iterator[None]:
    if emit is None:
        yield
        return
    key = dict(type="subagent_step", id=step_id, name=name)
    preview = {
        key: value[:600] if isinstance(value, str) else value
        for key, value in (args or {}).items()
        if isinstance(value, (str, int, float, bool))
    }
    emit(dict(**key, status="running", args=preview))
    status = "failed"
    try:
        yield
        status = result.get("status", "done")
    except InterruptedError:
        status = "stopped"
        raise
    finally:
        summary = {k: v for k, v in result.items() if k not in {"status", "trace_output"}}
        emit(dict(**key, status=status, summary=summary))


def activity_text(emit: Callable[[dict[str, Any]], None] | None, text: str) -> None:
    if emit is not None and (text := text.strip()):
        emit(dict(type="subagent_text", text=text[:2000], truncated=len(text) > 2000))


def upgrade_explore_trace(process: dict[str, Any]) -> None:
    """저장된 턴과 평가 보고서의 탐색 기록을 현재 키로 읽는다."""
    for step in process.get("steps") or ():
        if isinstance(step, dict) and step.get("tool") == "explore" and "reader" in step:
            step.setdefault("explore", step.pop("reader"))


class EventBuffer:
    def __init__(self, *, clock: Callable[[], float] = monotonic) -> None:
        self.clock, self.started = clock, clock()
        self.lock = RLock()
        self.events: list[dict[str, Any]] = []
        self.seq = 0
        self.truncated = False
        self.finished = False
        self._recording = True
        self._mail_ids: set[int] = set()

    def observe_mails(self, mail_ids: Iterable[int]) -> None:
        with self.lock:
            if self._recording:
                self._mail_ids.update(mail_ids)

    @property
    def mail_ids(self) -> frozenset[int]:
        with self.lock:
            return frozenset(self._mail_ids)

    def stop_recording(self) -> frozenset[int]:
        """Freeze the observed sources and prevent late events before checking sources."""
        with self.lock:
            self._recording = False
            return frozenset(self._mail_ids)

    @classmethod
    def interrupted(cls, process: dict[str, Any], failure: dict[str, Any] | None = None) -> dict[str, Any]:
        buffer = cls()
        buffer.events = list(process.get("events", []))
        buffer.seq = max((e["seq"] for e in buffer.events), default=0)
        buffer.truncated = bool(process.get("truncated"))
        if buffer.events:
            buffer.started -= buffer.events[-1]["t"]
        buffer.end("failed", "interrupted", failure=failure)
        return {**process, **buffer.snapshot()}

    def emit(self, value: dict[str, Any]) -> None:
        with self.lock:
            if self._recording:
                self._append(value)

    def _append(self, value: dict[str, Any]) -> None:
        self.seq += 1
        self.events.append({**value, "seq": self.seq, "t": round(self.clock() - self.started, 3)})
        self._bound()

    def _bound(self) -> None:
        def chars() -> int:
            return sum(len(e.get("text", "")) for e in self.events if e["type"] in TEXT_EVENTS)

        for kinds in (
            {"subagent_text"},
            {"subagent_step"},
            {"thinking_delta"},
            {"draft_delta", "assistant_delta"},
            {"model_start", "model_end"},
            {"tokens"},
            {"stage"},
        ):
            while len(self.events) > 500 or (kinds & TEXT_EVENTS and chars() > 200000):
                index = next((i for i, e in enumerate(self.events) if e["type"] in kinds), None)
                if index is None:
                    break
                self.events.pop(index)
                self.truncated = True
        excess = chars() - 200000
        for event in self.events:
            if excess <= 0:
                break
            if event["type"] in {"draft", "assistant_text"}:
                cut = min(excess, len(event["text"]))
                event["text"] = event["text"][: len(event["text"]) - cut]
                event["truncated"] = self.truncated = True
                excess -= cut

    def redact(self) -> None:
        """Remove source-derived text before saving a source_gone execution."""
        with self.lock:
            for event in self.events:
                if event["type"] in TEXT_EVENTS:
                    event["text"] = ""
                elif event["type"] == "subagent_step":
                    event.pop("args", None)
                elif event["type"] == "verify":
                    event["removed"] = [{**r, "text": ""} for r in event["removed"]]
                elif event["type"] == "end":
                    event.update(status="failed", error="source_gone")

    def end(
        self,
        status: str,
        error: str | None = None,
        detail: str | None = None,
        failure: dict[str, Any] | None = None,
    ) -> None:
        """detail은 실패 이유 코드(예: 근거 확인 실패의 connection)이며 메시지는 담지 않는다.

        failure는 실패 원인 객체(코드·단계·span·짧은 원인, 메일 글 없음)다.
        """
        with self.lock:
            if self.finished:
                return
            self._recording = False
            extra = {
                **({"error": error} if error else {}),
                **({"detail": detail} if detail else {}),
                **({"failure": failure} if failure else {}),
            }
            self._append(dict(type="end", status=status, **extra))
            self.finished = True

    def close_failed(self, failure: dict[str, Any]) -> None:
        """끝 기록(end·DB 저장)이 실패했을 때의 최소 end 사건.

        스트림이 반드시 끝나도록 end()를 거치지 않고 남긴다.
        """
        with self.lock:
            if self.finished:
                return
            self._recording = False
            self._append(dict(type="end", status="failed", error="internal", failure=failure))
            self.finished = True

    def snapshot(self, after: int = 0) -> dict[str, Any]:
        with self.lock:
            return dict(events=[dict(e) for e in self.events if e["seq"] > after], truncated=self.truncated)
