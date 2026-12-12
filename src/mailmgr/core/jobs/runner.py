"""작업 실행기: 묶음 처리, 진행 위치 저장, 이어하기, 일시정지, 실패 항목 격리.

작업은 "진행 위치로 다음 묶음 처리 → 한 트랜잭션으로 저장"의 반복이다. 묶음의 데이터, 진행 위치, 진행률,
실패 기록, 이벤트가 모두 같은 트랜잭션에 들어가므로, 어느 순간 프로세스가 죽어도 마지막으로 커밋된 묶음
다음부터 이어진다(docs/product-specs/initial-build-spec.md의 이어하기 수용 기준).
"""

from __future__ import annotations

import json
import logging
import sqlite3
import traceback
from collections.abc import Callable, Mapping
from contextlib import closing
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Protocol, TypeVar

from mailmgr.core.jobs.gpu import GpuInterrupted
from mailmgr.core.jobs.interrupt import JobInterrupted, NeedsPreparation, background_work
from mailmgr.core.jobs.wait import job_wait
from mailmgr.core.store.db import Store, now_utc, savepoint, write_label

T = TypeVar("T")

# 한 묶음이 트랜잭션 밖 계산을 요청할 수 있는 최대 횟수(스캔 문서의 쪽마다 한 번 등).
MAX_PREPARATIONS = 10_000


def _never() -> bool:
    return False


def keep_after_rollback(conn: sqlite3.Connection, exc: BaseException) -> None:
    """되돌린 쓰기 가운데 남겨야 할 기록(예: LLM 실행 기록)을 예외가 들고 있으면 다시 쓴다.

    예외 쪽 `keep_after_rollback(conn)`에 맡겨 작업 실행기는 기록 내용을 모른다. 감싼 예외도 따라간다.
    """
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        keep = getattr(current, "keep_after_rollback", None)
        if callable(keep):
            keep(conn)
        current = current.__cause__ or current.__context__


FAILED_ITEMS = (
    " FROM job_failure f JOIN job j ON j.id=f.job_id"
    " WHERE j.kind=(SELECT kind FROM job WHERE id=?) AND f.stage=? AND f.resolved=0"
    " AND COALESCE(json_extract(j.params,'$.cancelled'),0)=0"
    " AND f.item_ref>? AND (? IS NULL OR f.job_id=?)"
)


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
    remaining: int | None = None  # 이번 묶음 뒤 이 작업이 처리할 항목 수
    # 항목은 모두 저장했고 끝 정리만 남았다(done=False와 함께). 실행기는 묶음 수에 넣지 않고 이어 돈다.
    # 끝 정리의 긴 조회·파일 일을 prepare_batch에서 하려면 먼저 이 묶음을 커밋해야 하기 때문이다.
    # 항목을 다루지 않는 준비 묶음(검색 색인의 키워드 행 채우기)도 이렇게 알린다.
    closing: bool = False


class BatchContext:
    """run_batch는 쓰기 트랜잭션, 선택적 prepare_batch는 별도 읽기 연결을 받는다.

    stop_requested는 prepare_batch가 오래 걸리는 호출을 기다리는 동안 멈춤 요청을 확인할 때 쓴다.
    """

    def __init__(
        self,
        conn: sqlite3.Connection,
        job_id: int,
        params: Mapping[str, Any],
        stop_requested: Callable[[], bool] | None = None,
    ) -> None:
        self.conn = conn
        self.job_id = job_id
        self.params = params
        self.failures = 0
        self.stop_requested: Callable[[], bool] = stop_requested or (lambda: False)

    def isolate(self, stage: str, item_ref: str, fn: Callable[[], T]) -> T | None:
        """항목 하나를 처리한다. 예외가 나면 그 항목의 쓰기만 되돌리고 실패 목록에 남긴 뒤 None을 돌려준다."""
        try:
            with savepoint(self.conn, "job_item"):
                result = fn()
                self.resolve(stage, item_ref)
                return result
        except Exception as exc:  # 한 항목 때문에 전체가 멈추지 않게 한다
            logging.getLogger(__name__).exception(
                "", extra={"safe_event": "job_item_exception", "job_id": self.job_id}
            )
            self.failures += 1
            keep_after_rollback(self.conn, exc)
            error = "".join(traceback.format_exception_only(exc)).strip()[:2000]
            self.conn.execute(
                "INSERT INTO job_failure (job_id, stage, item_ref, error, last_at) VALUES (?, ?, ?, ?, ?)"
                " ON CONFLICT(job_id, stage, item_ref) DO UPDATE SET"
                " error = excluded.error, attempts = attempts + 1, last_at = excluded.last_at, resolved = 0",
                (self.job_id, stage, item_ref, error, now_utc()),
            )
            return None

    def record_failure(self, stage: str, item_ref: str, error: str) -> None:
        """트랜잭션을 되돌리지 않고 모델의 실패 상태와 함께 기록한다."""
        self.failures += 1
        self.conn.execute(
            "INSERT INTO job_failure(job_id,stage,item_ref,error,last_at) VALUES (?,?,?,?,?)"
            " ON CONFLICT(job_id,stage,item_ref) DO UPDATE SET error=excluded.error,"
            " attempts=attempts+1,last_at=excluded.last_at,resolved=0",
            (self.job_id, stage, item_ref, error, now_utc()),
        )

    def resolve(self, stage: str, item_ref: str) -> None:
        """같은 종류 또는 명시한 재시도 원본의 실패를 해결한다. 기능은 작업 표에 직접 쓰지 않는다."""
        self.conn.execute(
            "UPDATE job_failure SET resolved=1 WHERE stage=? AND item_ref=? AND resolved=0"
            " AND (job_id IN (SELECT id FROM job WHERE kind=(SELECT kind FROM job WHERE id=?))"
            " OR job_id=?)",
            (stage, item_ref, self.job_id, self.params.get("retry_job_id")),
        )

    def failed_items(self, stage: str, after: str, limit: int) -> list[str]:
        """이벤트 커서를 이미 지난 실패도 재시도할 수 있게 자기 작업의 실패 참조를 읽는다."""
        return [
            str(row[0])
            for row in self.conn.execute(
                "SELECT DISTINCT f.item_ref" + FAILED_ITEMS + " ORDER BY f.item_ref LIMIT ?",
                (
                    self.job_id,
                    stage,
                    after,
                    self.params.get("retry_job_id"),
                    self.params.get("retry_job_id"),
                    limit,
                ),
            )
        ]

    def failed_count(self, stage: str, after: str) -> int:
        """재시도 선택과 같은 범위에서 다음 커서 뒤의 실패 참조만 센다."""
        return int(
            self.conn.execute(
                "SELECT COUNT(DISTINCT f.item_ref)" + FAILED_ITEMS,
                (self.job_id, stage, after, self.params.get("retry_job_id"), self.params.get("retry_job_id")),
            ).fetchone()[0]
        )


class JobHandler(Protocol):
    """선택적 prepare_batch는 읽기·계산만 한다. finish는 완료·실패·일시정지 때 정리한다."""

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

    def run(
        self,
        job_id: int,
        *,
        max_batches: int | None = None,
        stop_requested: Callable[[], bool] | None = None,
    ) -> JobState:
        """작업을 끝나거나 멈출 때까지 돌린다. 이미 진행한 작업은 저장된 진행 위치부터 이어 한다."""
        job = self._load(job_id)
        if job["state"] == JobState.DONE:
            return JobState.DONE
        if json.loads(job["params"]).get("cancelled"):
            return JobState.FAILED
        handler = self.handlers[job["kind"]]
        try:
            with (
                background_work(stop_requested),
                job_wait(self.store.data_dir, job_id),
                write_label(str(job["kind"])),
            ):
                return self._run(job_id, handler, max_batches, stop_requested)
        finally:
            finish = getattr(handler, "finish", None)
            if finish is not None:
                finish()

    def _run(
        self,
        job_id: int,
        handler: JobHandler,
        max_batches: int | None,
        stop_requested: Callable[[], bool] | None,
    ) -> JobState:
        params = json.loads(self._load(job_id)["params"])
        with self.store.batch() as conn:
            conn.execute(
                "UPDATE job SET state = ?, pause_requested = 0, error = NULL,"
                " started_at = COALESCE(started_at, ?) WHERE id = ?",
                (JobState.RUNNING, now_utc(), job_id),
            )
        batches = preparations = 0
        while True:
            if max_batches is not None and batches >= max_batches:
                return JobState.RUNNING
            if self._load(job_id)["pause_requested"] or (stop_requested and stop_requested()):
                self._set_state(job_id, JobState.PAUSED)
                return JobState.PAUSED
            try:
                cursor = self._cursor(self.store.writer, job_id)
                prepare = getattr(handler, "prepare_batch", None)
                if prepare is not None:
                    # 파일 열기·모델 추론은 쓰기 트랜잭션 전에 한다. 결과와 체크포인트만 함께 저장한다.
                    with closing(self.store.reader()) as reader:
                        reader.execute("BEGIN")
                        prepare(BatchContext(reader, job_id, params, stop_requested), cursor)
                    if stop_requested and stop_requested():
                        raise GpuInterrupted()
                try:
                    with self.store.batch() as conn:
                        ctx = BatchContext(conn, job_id, params, stop_requested)
                        result = handler.run_batch(ctx, cursor)
                        self._save_progress(conn, job_id, result)
                except NeedsPreparation as need:
                    # 묶음은 되돌려졌다. LLM 호출·GPU 자리 대기를 트랜잭션 밖에서 하고 같은 묶음을 다시 돈다.
                    preparations += 1
                    if preparations > MAX_PREPARATIONS:
                        raise RuntimeError("묶음이 밖에서 할 계산을 끝없이 요청했다") from None
                    need.work(stop_requested or _never)
                    continue
                preparations = 0
            except (GpuInterrupted, JobInterrupted) as exc:
                with self.store.batch() as conn:
                    conn.execute(
                        "UPDATE job SET state=?,pause_requested=0,error=? WHERE id=?"
                        " AND COALESCE(json_extract(params,'$.cancelled'),0)=0",
                        (JobState.PAUSED, exc.reason, job_id),
                    )
                return JobState.PAUSED
            except Exception as exc:
                logging.getLogger(__name__).exception(
                    "", extra={"safe_event": "job_exception", "job_id": job_id}
                )
                # 묶음 전체가 실패하면(원천을 열 수 없음 등) 진행 위치는 그대로 두고 작업을 실패로 표시한다.
                with self.store.batch() as conn:
                    keep_after_rollback(conn, exc)
                    on_failure = getattr(handler, "on_failure", None)
                    if on_failure is not None:
                        on_failure(BatchContext(conn, job_id, params), exc)
                    conn.execute(
                        "UPDATE job SET state = ?, error = ? WHERE id = ?",
                        (JobState.FAILED, "".join(traceback.format_exception_only(exc)).strip(), job_id),
                    )
                return JobState.FAILED
            if not result.closing:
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
            conn.execute(
                "UPDATE job SET state = ?, pause_requested = 0 WHERE id = ?"
                " AND COALESCE(json_extract(params,'$.cancelled'),0)=0",
                (state, job_id),
            )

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
            "UPDATE job SET progress_done = progress_done + ?, progress_total = CASE"
            " WHEN ? IS NOT NULL THEN progress_done + ? + ? ELSE COALESCE(?, progress_total) END,"
            " state = ?, finished_at = ? WHERE id = ?",
            (
                result.processed,
                result.remaining,
                result.processed,
                result.remaining,
                result.total,
                JobState.DONE if result.done else JobState.RUNNING,
                now if result.done else None,
                job_id,
            ),
        )
