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

# 호출이 끝나면 합칠 수 있는 글 조각(2026-12-14). 같은 종류·call·attempt끼리 잇는다.
DELTA_EVENTS = frozenset({"thinking_delta", "assistant_delta", "draft_delta"})
MAX_EVENTS = 500
MAX_TEXT_CHARS = 200000
# 합친 사건이 기억하는 조각 위치의 턴 합계 상한. 넘으면 더 합치지 않고 지금 순서로 버린다(위치를 뭉개면
# 커서 잘라 내기가 틀어지므로). 저장 크기는 위치 하나에 약 12~25바이트, 최대 약 60~125KB다.
MAX_MERGED_PARTS = 5000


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

    def _merge_fragments(self, *, live: bool = False) -> None:
        """끝난 호출(model_end를 받은 call)의 글 조각을 종류·call·attempt마다 한 사건으로 합친다.

        합친 사건은 마지막 조각의 seq·자리, 첫 조각의 t를 갖고, 조각마다 (seq, 글 위치, t)를 `_parts`에
        기억한다. `snapshot(after)`가 커서 뒤 조각의 글만 잘라 주므로 이어 받는 화면이 빠뜨리거나 겹치지
        않는다. 다시 시도 표시(reset)는 합치지 않고, 그 앞뒤를 따로 합친다(화면이 reset에서 글을 비운다).
        """
        ended = {e.get("call") for e in self.events if e["type"] == "model_end"}
        # 끝난 호출만으로 모자라면 흐르는 호출의 이미 쌓인 조각도 합친다. 연결된 화면은 이미 받은 번호라
        # 다시 받지 않고(seq ≤ 커서), 다시 붙는 화면은 커서 뒤 글만 받는다. 버리는 것보다 낫다.
        segment: dict[object, int] = {}
        groups: dict[tuple[object, ...], list[int]] = {}
        budget = MAX_MERGED_PARTS - sum(len(e.get("_parts") or ()) for e in self.events)
        for index, event in enumerate(self.events):
            if event["type"] not in DELTA_EVENTS or not (live or event.get("call") in ended):
                continue
            call = event.get("call")
            if event.get("reset"):
                segment[call] = segment.get(call, 0) + 1
                continue
            key = (event["type"], call, event.get("attempt"), segment.get(call, 0))
            groups.setdefault(key, []).append(index)
        drop: set[int] = set()
        for indices in groups.values():
            if len(indices) < 2:
                continue
            fragments = [self.events[i] for i in indices]
            # 이미 합친 사건의 위치는 예산에 들어 있으므로 새로 기억할 조각 수만 센다.
            added = sum(0 if f.get("_parts") else 1 for f in fragments)
            if added > budget:
                continue
            budget -= added
            text, parts = "", []
            for fragment in fragments:
                for seq, offset, t in fragment.get("_parts") or ((fragment["seq"], 0, fragment["t"]),):
                    parts.append((seq, len(text) + offset, t))
                text += fragment["text"]
            first = fragments[0]
            merged = {k: v for k, v in first.items() if k not in {"seq", "t", "text", "_parts"}}
            self.events[indices[-1]] = {
                **merged,
                "text": text,
                "seq": fragments[-1]["seq"],
                "t": parts[0][2],
                "_parts": parts,
            }
            drop.update(indices[:-1])
        if drop:
            self.events = [e for i, e in enumerate(self.events) if i not in drop]

    def _bound(self) -> None:
        def chars() -> int:
            return sum(len(e.get("text", "")) for e in self.events if e["type"] in TEXT_EVENTS)

        if len(self.events) > MAX_EVENTS:
            self._merge_fragments()
        if len(self.events) > MAX_EVENTS:
            self._merge_fragments(live=True)
        # 구조 사건(model_start·model_end, tool_*, draft, verify, end 등)은 버리지 않는다.
        for kinds in (
            {"subagent_text"},
            {"subagent_step"},
            {"thinking_delta"},
            {"draft_delta", "assistant_delta"},
            {"tokens"},
            {"stage"},
        ):
            while len(self.events) > MAX_EVENTS or (kinds & TEXT_EVENTS and chars() > MAX_TEXT_CHARS):
                index = next((i for i, e in enumerate(self.events) if e["type"] in kinds), None)
                if index is None:
                    break
                self.events.pop(index)
                self.truncated = True
        excess = chars() - MAX_TEXT_CHARS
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

    def record(self) -> dict[str, Any]:
        """턴 끝 저장용. 사건과 함께 합친 조각의 위치(`event_parts`, 있을 때만)를 둔다.

        저장된 턴을 커서로 이어 받을 때도 같은 잘라 내기를 하기 위해서다. 화면에는 내보내지 않는다.
        """
        with self.lock:
            parts = {str(e["seq"]): e["_parts"] for e in self.events if e.get("_parts")}
            return {**self.snapshot(), **({"event_parts": parts} if parts else {})}

    def snapshot(self, after: int = 0) -> dict[str, Any]:
        """`after` 뒤 사건. 합친 조각은 커서 뒤 조각의 글만 준다(재연결이 빠뜨리거나 겹치지 않게)."""
        with self.lock:
            return dict(
                events=[_visible(e, after) for e in self.events if e["seq"] > after], truncated=self.truncated
            )


def cursor_events(
    events: Iterable[dict[str, Any]], event_parts: dict[str, Any] | None, after: int
) -> list[dict[str, Any]]:
    """저장된 사건의 `after` 뒤. 합친 조각은 저장한 위치로 커서 뒤 글만 준다."""
    parts = event_parts or {}
    return [_visible({**e, "_parts": parts.get(str(e["seq"]))}, after) for e in events if e["seq"] > after]


def _visible(event: dict[str, Any], after: int) -> dict[str, Any]:
    value = {k: v for k, v in event.items() if k != "_parts"}
    parts = event.get("_parts")
    if parts and parts[0][0] <= after:
        _, offset, t = next(p for p in parts if p[0] > after)
        value.update(text=event["text"][offset:], t=t)
    return value
