"""LLM 실행 기록(`ai_run`) 쓰기와, 트랜잭션이 되돌려져도 기록을 다시 남기는 예외."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

RunRow = tuple[Any, ...]


def insert_run(conn: sqlite3.Connection, row: RunRow) -> int:
    cur = conn.execute(
        "INSERT INTO ai_run (stage, endpoint, model, prompt_version, params, started_at, finished_at,"
        " input_tokens, output_tokens, status, error, attempt, cached_input_tokens)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        row,
    )
    if cur.lastrowid is None:
        raise RuntimeError("실행 기록 번호를 받지 못했다")
    return cur.lastrowid


def record_run_counts(conn: sqlite3.Connection, run_id: int, **counts: int) -> None:
    """저장 결과의 수치만 모델 실행 기록에 더한다."""
    conn.execute("UPDATE ai_run SET params=json_patch(params,?) WHERE id=?", (json.dumps(counts), run_id))


class KeepsRuns(Exception):
    """호출을 멈추는 예외(연결 실패·시간 초과·요청 한도)가 그때까지 보낸 시도의 기록을 들고 간다.

    작업 묶음·항목은 예외가 나면 쓰기를 되돌리므로 기록도 사라진다. 작업 실행기가 되돌린 뒤
    `keep_after_rollback(conn)`을 부르면 기록만 다시 쓴다. 밖에서 미리 한 호출(OutsideWork)은 묶음을
    다시 돌 때 같은 예외 객체를 다시 내므로, 부를 때마다 쓴다(되돌림마다 한 번 부른다).
    """

    def __init__(self, *args: object) -> None:
        super().__init__(*args)
        self.runs: list[RunRow] = []

    def keep_after_rollback(self, conn: sqlite3.Connection) -> None:
        for row in self.runs:
            insert_run(conn, row)
