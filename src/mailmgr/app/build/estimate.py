"""가져오기 예상 시간의 재료: 이 PC에서 잰 읽기·처리 속도와 이미 가진 메일의 날짜별 수.

화면이 시작일마다 바로 계산한다(초기 구축 설계 "가져오기 시작일"). 해석은 시간대 규칙을 따르므로 넣지 않는다.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

# 기록이 없을 때의 기준 속도(초/통). 2026-11-26 파일럿 e2e: PST 74통 읽기 약 1초,
# 물결 123통 126~180초(등재 판정 사내 API). 로컬 모델 판정이면 더 느릴 수 있어 넉넉히 잡는다.
CAPTURE_SECONDS = 0.02
PIPELINE_SECONDS = 2.0
# 처음 가져오기의 날짜 훑기(값싼 속성만 읽음). 재지 않는 기준값이다.
SCAN_SECONDS = 0.002
_SECONDS = "(julianday(j.finished_at)-julianday(j.started_at))*86400"


def speeds(conn: sqlite3.Connection) -> dict[str, Any]:
    captured = conn.execute(
        f"SELECT SUM({_SECONDS}),SUM(j.progress_done) FROM job j"  # noqa: S608 - 고정 SQL
        " WHERE j.kind IN ('ingestion.pst_capture','ingestion.com_capture') AND j.state='done'"
        " AND j.started_at IS NOT NULL AND j.finished_at IS NOT NULL AND j.progress_done>0"
        " AND json_extract(j.params,'$.retry_failed') IS NULL"
    ).fetchone()
    seconds = mails = 0.0
    for build_id, params in conn.execute("SELECT id,params FROM build WHERE params LIKE '%wave_mail_ids%'"):
        count = sum(len(ids) for ids in json.loads(params).get("wave_mail_ids", {}).values())
        spent = conn.execute(
            f"SELECT SUM({_SECONDS}) FROM build_step s JOIN job j ON j.id=s.job_id"  # noqa: S608 - 고정 SQL
            " WHERE s.build_id=? AND json_extract(s.params,'$.wave') IS NOT NULL AND j.state='done'"
            " AND j.started_at IS NOT NULL AND j.finished_at IS NOT NULL",
            (build_id,),
        ).fetchone()[0]
        if count and spent:
            seconds, mails = seconds + spent, mails + count
    capture = captured[0] / captured[1] if captured[0] and captured[1] else None
    pipeline = seconds / mails if mails else None
    return {
        "capture_seconds": capture or CAPTURE_SECONDS,
        "pipeline_seconds": pipeline or PIPELINE_SECONDS,
        "scan_seconds": SCAN_SECONDS,
        "measured": capture is not None and pipeline is not None,
    }


def stored_days(conn: sqlite3.Connection) -> dict[str, Any]:
    """이미 가진 메일(첨부 안 메일·인용 복원 메일 제외)의 로컬 날짜별 수."""
    days: dict[str, int] = {}
    dateless = 0
    for day, count in conn.execute(
        "SELECT date(COALESCE(received_at,sent_at),'localtime') AS day,COUNT(*) FROM mail"
        " WHERE embedded_in_attachment_id IS NULL AND is_restored=0 GROUP BY day"
    ):
        if day is None:
            dateless += int(count)
        else:
            days[str(day)] = int(count)
    return {"days": days, "dateless": dateless}
