"""앱 소유 해석 설정과 내용 없는 잔여량·처리 속도 조회."""

import json
import math
import sqlite3
from datetime import datetime
from typing import Any

from mailmgr.core.config import ConfigStore, default_config_store
from mailmgr.core.config.models import MAX_LANES
from mailmgr.core.config.start_date import load_cutoff
from mailmgr.core.file_skip import skip_rule
from mailmgr.features.interpretation.domain.window import InterpretationSchedule, InterpretationWindow
from mailmgr.features.interpretation.recent import pending_work
from mailmgr.features.triage.mailbox import owner_identity
from mailmgr.features.triage.service import current_state

WINDOW_KEY = "interpretation.window"
# 해석 단계가 모두 사내·외부 API일 때 동시에 해석할 항목 수(첨부 설계 "외부 API 동시 해석").
PARALLEL_KEY = "interpretation.parallel"
DEFAULT_PARALLEL = 16


def _weekly_schedule(value: dict[str, Any]) -> InterpretationSchedule:
    return InterpretationSchedule(
        weekday=InterpretationWindow(**value["weekday"]),
        weekend=InterpretationWindow(**value["weekend"]),
    )


def load_schedule(config: ConfigStore) -> InterpretationSchedule:
    value = config.get(WINDOW_KEY, {})
    if "weekday" in value:
        return _weekly_schedule(value)
    window = InterpretationWindow(**value)
    return InterpretationSchedule(weekday=window, weekend=window)


def hourly_window_open(config: ConfigStore, now: datetime) -> bool:
    value = config.get(WINDOW_KEY, {})
    return "weekday" in value and _weekly_schedule(value).contains(now)


def load_parallel(config: ConfigStore) -> int:
    value = config.get(PARALLEL_KEY, DEFAULT_PARALLEL)
    return (
        value
        if isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= MAX_LANES
        else DEFAULT_PARALLEL
    )


def backlog(conn: sqlite3.Connection, config: ConfigStore | None = None) -> dict[str, Any]:
    cfg = config or default_config_store()
    owners = owner_identity(conn, config).addresses
    cutoff = load_cutoff(cfg)
    skipped = skip_rule(cfg).skipped_hashes(conn)
    remaining = sum(
        len(work.mail_ids) for work in pending_work(conn, current_state, owners, cutoff, skipped=skipped)
    )
    speed = None
    # 0통 처리하고 미룬 실행은 이전의 실제 측정값을 지우지 않는다.
    for row in conn.execute(
        "SELECT result FROM build_step WHERE kind='interpretation.recent'"
        " AND result IS NOT NULL ORDER BY id DESC"
    ):
        result = json.loads(row[0])
        count, elapsed = result.get("processed_mails", 0), result.get("elapsed_seconds", 0)
        if count > 0 and elapsed > 0:
            speed = elapsed / count
            break
    return {
        "remaining_mails": remaining,
        "seconds_per_mail": speed,
        "estimated_days": math.ceil(
            remaining * speed * 7 / load_schedule(config or default_config_store()).weekly_seconds
        )
        if speed is not None
        else None,
    }
