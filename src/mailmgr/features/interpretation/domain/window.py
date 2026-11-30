"""로컬 시각의 해석 시간대. 시계나 설정 저장소에 의존하지 않는다."""

import re
from dataclasses import dataclass
from datetime import datetime, time, timedelta


@dataclass(frozen=True)
class InterpretationWindow:
    start: str = "02:00"
    end: str = "07:00"

    def __post_init__(self) -> None:
        pattern = r"(?:[01][0-9]|2[0-3]):[0-5][0-9]"
        if any(not re.fullmatch(pattern, value) for value in (self.start, self.end)):
            raise ValueError("AI 정리 시간대는 HH:MM 형식의 로컬 시각이어야 합니다")
        if self.start == self.end:
            raise ValueError("AI 정리 시작과 끝 시각은 달라야 합니다")

    def contains(self, at: datetime) -> bool:
        now = at.time()
        start, end = time.fromisoformat(self.start), time.fromisoformat(self.end)
        return start <= now < end if start < end else now >= start or now < end

    def ends_at(self, at: datetime) -> datetime | None:
        """시간대 안이면 현재 구간의 끝, 밖이면 None. 입력의 로컬 시간대를 보존한다."""
        if not self.contains(at):
            return None
        end = at.replace(hour=int(self.end[:2]), minute=int(self.end[3:]), second=0, microsecond=0)
        return end if end > at else end + timedelta(days=1)

    @property
    def daily_seconds(self) -> int:
        start = int(self.start[:2]) * 60 + int(self.start[3:])
        end = int(self.end[:2]) * 60 + int(self.end[3:])
        return ((end - start) % (24 * 60)) * 60
