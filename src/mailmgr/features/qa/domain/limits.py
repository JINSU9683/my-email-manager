"""한 턴의 호출·시간 예산과 다시 검색 순서."""

from collections.abc import Callable, Sequence
from time import monotonic
from typing import Literal

MAX_RESEARCH = 2
FINAL_GRACE_S = 60
Strategy = Literal["rewrite", "relax", "okf"]


class Budget:
    """메인 호출만 take_call로 센다. clock은 단조 시계이며 시험에서 주입한다."""

    def __init__(
        self, max_calls: int = 8, time_limit_s: float = 300, *, clock: Callable[[], float] = monotonic
    ) -> None:
        if max_calls < 1 or time_limit_s <= 0:
            raise ValueError("invalid_budget")
        self.max_calls = max_calls
        self.time_limit_s = time_limit_s
        self.clock = clock
        self.started = clock()
        self.calls = 0

    @property
    def elapsed(self) -> float:
        return max(0.0, self.clock() - self.started)

    def time_left(self, *, final: bool = False) -> float:
        """final이면 마무리·근거 확인용 60초를 포함한다."""
        return max(0.0, self.time_limit_s + (FINAL_GRACE_S if final else 0) - self.elapsed)

    @property
    def exhausted(self) -> bool:
        return self.calls >= self.max_calls or self.time_left() <= 0

    def take_call(self) -> bool:
        """상한 안에서만 메인 호출을 하나 예약한다. 마무리 호출은 별도다."""
        if self.exhausted:
            return False
        self.calls += 1
        return True


def next_strategy(
    research_used: int, tried: Sequence[str], *, new_query: str | None = None, has_filters: bool = False
) -> Strategy | None:
    """턴 전체 사용 횟수와 이번 탐색의 tried를 받아 쓸 수 있는 다음 방법을 고른다."""
    if research_used >= MAX_RESEARCH:
        return None
    if new_query and new_query.strip() and "rewrite" not in tried:
        return "rewrite"
    if has_filters and "relax" not in tried:
        return "relax"
    return "okf" if "okf" not in tried else None
