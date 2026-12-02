"""정규화 시간 요약. 회사 PC 로그는 밖으로 꺼낼 수 없어 사람이 옮겨 적을 숫자 한 줄만 만든다.

메일 내용(제목·주소·본문)은 담지 않는다. 메일 번호는 이 PC의 DB 행 번호다.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from time import perf_counter

PHASES = ("읽기", "본문", "스레드", "인용", "저장")


@dataclass
class NormalizeTiming:
    mails: int = 0
    phases: dict[str, float] = field(default_factory=lambda: dict.fromkeys(PHASES, 0.0))
    header_lookups: int = 0  # 인용 머리글(보낸 사람·시각)로 원본 메일을 찾은 조회 수
    header_seconds: float = 0.0
    compares: int = 0  # 머리글로 못 찾아 같은 대화의 메일과 본문을 견준 수
    # 인용 원본(본문 견주기·끼워 넣은 답변 찾기)이 아직 정규화되지 않아 원본에서 다시 해석한 수.
    # 물결은 최신 메일부터라 답장이 원본보다 먼저 정규화된다.
    reparses: int = 0
    reparse_seconds: float = 0.0
    slowest_id: int | None = None
    slowest_seconds: float = 0.0
    started: float | None = None

    def begin(self) -> None:
        if self.started is None:
            self.started = perf_counter()

    def mail_done(self, mail_id: int, seconds: float) -> None:
        self.mails += 1
        if seconds > self.slowest_seconds:
            self.slowest_id, self.slowest_seconds = mail_id, seconds

    def line(self) -> str:
        wall = perf_counter() - self.started if self.started is not None else sum(self.phases.values())
        other = max(0.0, wall - sum(self.phases.values()))
        parts = " ".join(f"{name} {_s(sec)}" for name, sec in self.phases.items())
        return (
            f"정규화 {self.mails}통 {_s(wall)}초: {parts} 기타 {_s(other)}"
            f" | 머리조회 {self.header_lookups}회 {_s(self.header_seconds)}초"
            f" 비교 {self.compares}회 재해석 {self.reparses}회 {_s(self.reparse_seconds)}초"
            f" | 최장 #{self.slowest_id if self.slowest_id is not None else '-'} {_s(self.slowest_seconds)}초"
        )


def _s(seconds: float) -> str:
    return f"{seconds:.0f}" if seconds >= 10 else f"{seconds:.1f}"
