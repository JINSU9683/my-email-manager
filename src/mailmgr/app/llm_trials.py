"""연결 시험 묶음의 대기 표시·중지 신호. 키·메일·모델 응답은 보관하지 않는다."""

from collections.abc import Callable
from dataclasses import dataclass, field
from math import ceil
from threading import Event, RLock
from time import monotonic
from typing import TypedDict


class TrialCallbacks(TypedDict, total=False):
    notify: Callable[[float | None], None]
    cancelled: Callable[[], bool]


@dataclass
class Trial:
    stopped: Event = field(default_factory=Event)
    until: float | None = None
    touched: float = field(default_factory=monotonic)
    guard: RLock = field(default_factory=RLock)

    def notify(self, seconds: float | None) -> None:
        with self.guard:
            self.touched = monotonic()
            self.until = monotonic() + seconds if seconds is not None else None

    def status(self) -> dict[str, int | bool | None]:
        with self.guard:
            return {
                "wait_seconds": max(0, ceil(self.until - monotonic())) if self.until is not None else None,
                "stopped": self.stopped.is_set(),
            }


class Trials:
    def __init__(self) -> None:
        self._guard = RLock()
        self._items: dict[str, Trial] = {}

    def get(self, ident: str) -> Trial:
        with self._guard:
            now = monotonic()
            # 다음 모델 요청 사이에도 취소 신호는 유지한다. 오래된 시험은 요청 때 정리한다.
            self._items = {key: value for key, value in self._items.items() if now - value.touched < 600}
            if ident not in self._items and len(self._items) >= 256:
                oldest = min(self._items, key=lambda key: self._items[key].touched)
                del self._items[oldest]
            trial = self._items.setdefault(ident, Trial())
            trial.touched = now
            return trial

    def callbacks(self, ident: str | None) -> TrialCallbacks:
        if ident is None:
            return {}
        trial = self.get(ident)
        return {"notify": trial.notify, "cancelled": trial.stopped.is_set}
