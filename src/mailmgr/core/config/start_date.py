"""가져오기 시작일: 모든 원천에 같은 로컬 날짜 하나(수집 설계 "가져오기 시작일").

원본층 시각은 `YYYY-MM-DDTHH:MM:SSZ`(UTC) 문자열이므로 경계도 같은 형식으로 만들어 문자열로 비교한다.
"""

from __future__ import annotations

import re
from datetime import UTC, date, datetime, time, tzinfo

from mailmgr.core.config.store import ConfigStore

START_DATE_KEY = "capture.start_date"
_STAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


def load_start_date(config: ConfigStore) -> date | None:
    value = config.get(START_DATE_KEY)
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def save_start_date(config: ConfigStore, value: date | None) -> None:
    config.set(START_DATE_KEY, value.isoformat() if value is not None else None)


def cutoff_utc(start: date | None, tz: tzinfo | None = None) -> str | None:
    """시작일 로컬 자정의 UTC 시각. `tz`를 주지 않으면 이 PC의 시간대를 쓴다."""
    if start is None:
        return None
    local = datetime.combine(start, time.min)
    aware = local.replace(tzinfo=tz) if tz is not None else local.astimezone()
    return aware.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_cutoff(config: ConfigStore) -> str | None:
    return cutoff_utc(load_start_date(config))


def in_range(stamp: str | None, cutoff: str | None) -> bool:
    """받은(없으면 보낸) 시각이 기간 안인지. 시작일이 있으면 시각 없는 메일은 기간 밖이다."""
    if cutoff is None:
        return True
    return bool(stamp) and str(stamp) >= cutoff


def cutoff_literal(cutoff: str) -> str:
    """SQL 문 안에 넣는 경계 값. 이 모듈이 만든 형식만 받는다."""
    if not _STAMP.fullmatch(cutoff):
        raise ValueError("가져오기 시작일 경계 형식이 아닙니다")
    return f"'{cutoff}'"
