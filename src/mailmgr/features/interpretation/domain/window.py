"""로컬 시각의 해석 시간대. 시계나 설정 저장소에 의존하지 않는다."""

import re
from dataclasses import dataclass
from datetime import datetime, time, timedelta


def _minutes(value: str) -> int:
    return int(value[:2]) * 60 + int(value[3:])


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
        return ((_minutes(self.end) - _minutes(self.start)) % (24 * 60)) * 60


@dataclass(frozen=True)
class InterpretationSchedule:
    weekday: InterpretationWindow
    weekend: InterpretationWindow

    def _window_for(self, weekday: int) -> InterpretationWindow:
        return self.weekday if weekday < 5 else self.weekend

    def contains(self, at: datetime) -> bool:
        today = self._window_for(at.weekday())
        yesterday = self._window_for((at.weekday() - 1) % 7)
        now = at.time()
        # 자정을 넘기는 아침 부분은 구간이 시작된 전날의 설정을 쓴다.
        return (now >= time.fromisoformat(today.start) and today.contains(at)) or (
            yesterday.start > yesterday.end and now < time.fromisoformat(yesterday.end)
        )

    @property
    def weekly_seconds(self) -> int:
        def overlap(previous: InterpretationWindow, current: InterpretationWindow) -> int:
            if previous.start < previous.end:
                return 0
            end = previous.end if current.start > current.end else min(previous.end, current.end)
            return max(0, _minutes(end) - _minutes(current.start)) * 60

        # 같은 시간대를 연속 쓰는 날에는 겹치지 않는다. 금→토, 일→월만 확인한다.
        return (
            5 * self.weekday.daily_seconds
            + 2 * self.weekend.daily_seconds
            - overlap(self.weekday, self.weekend)
            - overlap(self.weekend, self.weekday)
        )


def can_start(
    window: InterpretationWindow | InterpretationSchedule, at: datetime, stop_at: str | None
) -> bool:
    return (stop_at is None or at.astimezone() < datetime.fromisoformat(stop_at)) and window.contains(at)
