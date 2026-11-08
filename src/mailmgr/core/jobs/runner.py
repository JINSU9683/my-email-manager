"""작업 실행기: 묶음 처리, 진행 위치 저장, 이어하기, 일시정지, 실패 항목 격리.

작업은 "진행 위치로 다음 묶음 처리 → 한 트랜잭션으로 저장"의 반복이다. 묶음의 데이터, 진행 위치, 진행률,
실패 기록, 이벤트가 모두 같은 트랜잭션에 들어가므로, 어느 순간 프로세스가 죽어도 마지막으로 커밋된 묶음
다음부터 이어진다(docs/product-specs/initial-build-spec.md의 이어하기 수용 기준).
"""

from __future__ import annotations

import json
import sqlite3
import traceback
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Protocol, TypeVar

from mailmgr.core.store.db import Store, now_utc, savepoint

T = TypeVar("T")


class JobState(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    PAUSED = "paused"
    DONE = "done"
    FAILED = "failed"


@dataclass(frozen=True)
class BatchResult:
    cursor: Any  # JSON으로 저장할 수 있는 다음 진행 위치
    processed: int  # 이번 묶음에서 다룬 항목 수(실패 포함)
    done: bool
    total: int | None = None  # 알면 전체 항목 수


class BatchContext:
    """묶음 하나를 처리하는 동안 주어지는 문맥. `conn`은 이미 열린 트랜잭션이다."""

    def __init__(self, conn: sqlite3.Connection, job_id: int, params: Mapping[str, Any]) -> None:
        self.conn = conn
        self.job_id = job_id
        self.params = params
        self.failures = 0

    def isolate(self, stage: str, item_ref: str, fn: Callable[[], T]) -> T | None:
        """항목 하나를 처리한다. 예외가 나면 그 항목의 쓰기만 되돌리고 실패 목록에 남긴 뒤 None을 돌려준다."""
        try:
            with savepoint(self.conn, "job_item"):
                return fn()
        except Exception as exc:  # 한 항목 때문에 전체가 멈추지 않게 한다
            self.failures += 1
            error = "".join(traceback.format_exception_only(exc)).strip()[:2000]
            self.conn.execute(
                "INSERT INTO job_failure (job_id, stage, item_ref, error, last_at) VALUES (?, ?, ?, ?, ?)"
                " ON CONFLICT(job_id, stage, item_ref) DO UPDATE SET"
                " error = excluded.error, attempts = attempts + 1, last_at = excluded.last_at, resolved = 0",
                (self.job_id, stage, item_ref, error, now_utc()),
            )
            return None


class JobHandler(Protocol):
    """묶음 처리 계약. 선택적인 finish()는 완료·실패·일시정지 등 run 종료 때 호출한다."""

    kind: str

    def run_batch(self, ctx: BatchContext, cursor: Any | None) -> BatchResult: ...


class JobRunner:
    def __init__(self, store: Store, handlers: Mapping[str, JobHandler]) -> None:
        self.store = store
        self.handlers = dict(handlers)

    def submit(self, kind: str, params: Mapping[str, Any] | None = None) -> int:
        if kind not in self.handlers:
            raise ValueError(f"등록되지 않은 작업: {kind}")
        with self.store.batch() as conn:
            cur = conn.execute(
                "INSERT INTO job (kind, params, state, created_at) VALUES (?, ?, ?, ?)",
                (kind, json.dumps(dict(params or {}), sort_keys=True), JobState.QUEUED, now_utc()),
            )
            if cur.lastrowid is None:
                raise RuntimeError("작업 번호를 받지 못했다")
            return cur.lastrowid

    def request_pause(self, job_id: int) -> None:
        """다음 묶음 경계에서 멈추게 한다(다른 스레드에서 불러도 된다)."""
        with self.store.batch() as conn:
            conn.execute("UPDATE job SET pause_requested = 1 WHERE id = ?", (job_id,))

    def run(self, job_id: int, *, max_batches: int | None = None) -> JobState:
        """작업을 끝나거나 멈출 때까지 돌린다. 이미 진행한 작업은 저장된 진행 위치부터 이어 한다."""
        job = self._load(job_id)
        if job["state"] == JobState.DONE:
            return JobState.DONE
        handler = self.handlers[job["kind"]]
        try:
            return self._run(job_id, handler, max_batches)
        finally:
            finish = getattr(handler, "finish", None)
            if finish is not None:
                finish()

    def _run(self, job_id: int, handler: JobHandler, max_batches: int | None) -> JobState:
        params = json.loads(self._load(job_id)["params"])
        with self.store.batch() as conn:
            conn.execute(
                "UPDATE job SET state = ?, pause_requested = 0, error = NULL,"
                " started_at = COALESCE(started_at, ?) WHERE id = ?",
                (JobState.RUNNING, now_utc(), job_id),
            )
        batches = 0
        while True:
            if max_batches is not None and batches >= max_batches:
                return JobState.RUNNING
            if self._load(job_id)["pause_requested"]:
                self._set_state(job_id, JobState.PAUSED)
                return JobState.PAUSED
            try:
                with self.store.batch() as conn:
                    cursor = self._cursor(conn, job_id)
                    ctx = BatchContext(conn, job_id, params)
                    result = handler.run_batch(ctx, cursor)
                    self._save_progress(conn, job_id, result)
            except Exception as exc:
                # 묶음 전체가 실패하면(원천을 열 수 없음 등) 진행 위치는 그대로 두고 작업을 실패로 표시한다.
                with self.store.batch() as conn:
                    conn.execute(
                        "UPDATE job SET state = ?, error = ? WHERE id = ?",
                        (JobState.FAILED, "".join(traceback.format_exception_only(exc)).strip(), job_id),
                    )
                return JobState.FAILED
            batches += 1
            if result.done:
                return JobState.DONE

    def _load(self, job_id: int) -> sqlite3.Row:
        row: sqlite3.Row | None = self.store.writer.execute(
            "SELECT * FROM job WHERE id = ?", (job_id,)
        ).fetchone()
        if row is None:
            raise KeyError(f"없는 작업: {job_id}")
        return row

    def _set_state(self, job_id: int, state: JobState) -> None:
        with self.store.batch() as conn:
            conn.execute("UPDATE job SET state = ?, pause_requested = 0 WHERE id = ?", (state, job_id))

    @staticmethod
    def _cursor(conn: sqlite3.Connection, job_id: int) -> Any | None:
        row = conn.execute("SELECT cursor FROM job_checkpoint WHERE job_id = ?", (job_id,)).fetchone()
        return json.loads(row["cursor"]) if row else None

    @staticmethod
    def _save_progress(conn: sqlite3.Connection, job_id: int, result: BatchResult) -> None:
        now = now_utc()
        conn.execute(
            "INSERT INTO job_checkpoint (job_id, cursor, updated_at) VALUES (?, ?, ?)"
            " ON CONFLICT(job_id) DO UPDATE SET cursor = excluded.cursor, updated_at = excluded.updated_at",
            (job_id, json.dumps(result.cursor, sort_keys=True), now),
        )
        conn.execute(
            "UPDATE job SET progress_done = progress_done + ?, progress_total = COALESCE(?, progress_total),"
            " state = ?, finished_at = ? WHERE id = ?",
            (
                result.processed,
                result.total,
                JobState.DONE if result.done else JobState.RUNNING,
                now if result.done else None,
                job_id,
            ),
        )
