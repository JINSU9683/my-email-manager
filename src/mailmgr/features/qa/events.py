"""턴의 관찰 사건. 메일 도구 결과와 파일 로그를 받지 않는 메모리 버퍼."""

from collections.abc import Callable
from threading import RLock
from time import monotonic
from typing import Any

# 메일을 인용할 수 있는 모델 글. 합계 글자 상한과 출처 삭제 비우기를 함께 받는다.
TEXT_EVENTS = frozenset({"draft", "draft_delta", "thinking_delta", "assistant_text"})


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

    @classmethod
    def interrupted(cls, process: dict[str, Any]) -> dict[str, Any]:
        buffer = cls()
        buffer.events = list(process.get("events", []))
        buffer.seq = max((e["seq"] for e in buffer.events), default=0)
        buffer.truncated = bool(process.get("truncated"))
        if buffer.events:
            buffer.started -= buffer.events[-1]["t"]
        buffer.end("failed", "interrupted")
        return {**process, **buffer.snapshot()}

    def emit(self, value: dict[str, Any]) -> None:
        with self.lock:
            if self.finished:
                return
            self.seq += 1
            self.events.append({**value, "seq": self.seq, "t": round(self.clock() - self.started, 3)})
            self._bound()

    def _bound(self) -> None:
        def chars() -> int:
            return sum(len(e.get("text", "")) for e in self.events if e["type"] in TEXT_EVENTS)

        for kinds in (
            {"thinking_delta"},
            {"draft_delta"},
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
                elif event["type"] == "verify":
                    event["removed"] = [{**r, "text": ""} for r in event["removed"]]
                elif event["type"] == "end":
                    event.update(status="failed", error="source_gone")

    def end(self, status: str, error: str | None = None) -> None:
        with self.lock:
            self.emit(dict(type="end", status=status, **({"error": error} if error else {})))
            self.finished = True

    def snapshot(self, after: int = 0) -> dict[str, Any]:
        with self.lock:
            return dict(events=[dict(e) for e in self.events if e["seq"] > after], truncated=self.truncated)
