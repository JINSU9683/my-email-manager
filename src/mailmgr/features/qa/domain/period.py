"""질문 도구의 현지 시각 표시와 날짜 범위 계산.

모델이 "지난주·최근 7일"을 날짜로 계산하지 않고 질문의 표현을 그대로 넣게 한다. 주는 월요일에 시작한다.
"""

import calendar
import re
from datetime import date, datetime, timedelta

PERIOD_HELP = (
    "쓸 수 있는 값: today, yesterday, this_week, last_week, this_month, last_month, "
    "-7D·-2W·-1M(그만큼 앞의 날부터 오늘까지), 2026-09-03, 2026-09-01~2026-09-30, 2026-09-01~, ~2026-08-31"
)
_RELATIVE = re.compile(r"-(\d+)([DWM])")
_LIMITS = {"D": 3650, "W": 520, "M": 120}


class PeriodError(ValueError):
    def __init__(self) -> None:
        super().__init__("invalid_period")


def _months_back(day: date, months: int) -> date:
    index = day.year * 12 + day.month - 1 - months
    year, month = divmod(index, 12)
    month += 1
    return date(year, month, min(day.day, calendar.monthrange(year, month)[1]))


def _named(name: str, today: date) -> tuple[date, date] | None:
    monday = today - timedelta(days=today.weekday())
    first = today.replace(day=1)
    previous_last = first - timedelta(days=1)
    return {
        "today": (today, today),
        "yesterday": (today - timedelta(days=1), today - timedelta(days=1)),
        "this_week": (monday, today),
        "last_week": (monday - timedelta(days=7), monday - timedelta(days=1)),
        "this_month": (first, today),
        "last_month": (previous_last.replace(day=1), previous_last),
    }.get(name)


def _day(text: str) -> date:
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        raise PeriodError()
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise PeriodError() from None


def resolve_period(value: str, today: date) -> tuple[str | None, str | None]:
    """`(date_from, date_to)`. 열린 쪽은 None이다. 모르는 값·거꾸로 된 범위는 PeriodError."""
    text = value.strip()
    if named := _named(text.casefold(), today):
        return named[0].isoformat(), named[1].isoformat()
    if match := _RELATIVE.fullmatch(text.upper()):
        count, unit = int(match[1]), match[2]
        if not 1 <= count <= _LIMITS[unit]:
            raise PeriodError()
        if unit == "M":
            start = _months_back(today, count)
        else:
            start = today - timedelta(days=count * (7 if unit == "W" else 1))
        return start.isoformat(), today.isoformat()
    if "~" not in text:
        day = _day(text).isoformat()
        return day, day
    left, right = (part.strip() for part in text.split("~", 1))
    if not left and not right:
        raise PeriodError()
    first = _day(left) if left else None
    last = _day(right) if right else None
    if first and last and first > last:
        raise PeriodError()
    return (first.isoformat() if first else None), (last.isoformat() if last else None)


def local_time(value: str | None) -> str | None:
    """시간대가 있는 ISO 시각을 PC 현지 `YYYY-MM-DD HH:MM`으로. 그 밖의 값은 그대로 둔다.

    질문의 "어제·이번 주"와 메일 파일의 시각이 현지 시각이라, 모델이 읽는 글도 현지 시각으로 맞춘다.
    """
    if not value or "T" not in value:
        return value
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return value
    if moment.tzinfo is None:
        return value
    return moment.astimezone().strftime("%Y-%m-%d %H:%M")
