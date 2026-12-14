"""한 작업 스레드가 영속 빌드 큐를 차례로 실행한다. SQLite 연결은 스레드마다 따로 연다."""

from __future__ import annotations

import json
import logging
import queue
import sqlite3
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import Future
from contextlib import closing, contextmanager
from datetime import datetime, timedelta
from functools import partial
from time import monotonic
from typing import Any, TypeVar

from mailmgr.app.assembly import follow_chat_purges, gateway, handlers, open_chat_store, open_eval_store
from mailmgr.app.build.runs import (
    BUILD_JOBS,
    OUTLOOK_SYNC,
    PENDING_PST,
    RUN_KINDS,
    log_run,
    processed_count,
    run_capture_step,
)
from mailmgr.app.build.waves import pending_pipeline, pending_pipeline_count
from mailmgr.app.config import Settings
from mailmgr.app.interpretation import hourly_window_open
from mailmgr.app.reset_relink import relink, relink_chat
from mailmgr.app.search_runtime import SearchRuntime
from mailmgr.core.config import config_store
from mailmgr.core.config.start_date import load_cutoff
from mailmgr.core.file_skip import skip_rule
from mailmgr.core.jobs import GpuLease, JobHandler, JobRunner, JobState
from mailmgr.core.store import Store, now_utc
from mailmgr.features.ingestion.adapters.outlook_com import connect_outlook
from mailmgr.features.ingestion.com_job import COM_CAPTURE, ComCaptureJob
from mailmgr.features.ingestion.first_batch import FIRST_BATCH, FirstBatchJob
from mailmgr.features.ingestion.pst_job import PST_CAPTURE, PstCaptureJob
from mailmgr.features.search.service import clear_index

PIPELINE = (
    "ingestion.normalize",
    "triage.classify",
    "attachments.extract",
    "attachments.office",
    "attachments.lineage",
    "interpretation.recent",
    "interpretation.signatures",
    "interpretation.person_cards",
    "ingestion.okf_render",
    "search.index",
)
# 해석 단계(최근 메일·서명 정리·인물 카드)는 물결이 모두 끝난 뒤 한 번 돈다.
WAVE_PIPELINE = tuple(
    name
    for name in PIPELINE
    if name not in {"interpretation.recent", "interpretation.signatures", "interpretation.person_cards"}
)
WAVE_SIZES = {"initial": 200, "pst_add": 200, "hourly": 50, "nightly": 200, "sync": 200}
Factory = Callable[[Store, Settings], Mapping[str, JobHandler]]
# 인용 진단의 다시 파싱(수집 설계 "인용 진단에서 다시 파싱"). 단계는 요청이 정한다.
QUOTE_REPARSE = "quote_reparse"
THREAD_MERGE_REFRESH = "thread_merge_refresh"
T = TypeVar("T")


class BuildExistsError(RuntimeError):
    """같은 종류의 빌드가 이미 대기·진행·일시정지 중이다."""

    def __init__(self, build_id: int) -> None:
        super().__init__(f"빌드 {build_id}")
        self.build_id = build_id


def _wave_steps(size: int, number: int) -> list[tuple[str, dict[str, Any]]]:
    return [
        (name, {"wave": number, **({"wave_limit": size} if name == "ingestion.normalize" else {})})
        for name in WAVE_PIPELINE
    ]


def default_handlers(
    store: Store, settings: Settings, runtime: SearchRuntime | None = None
) -> Mapping[str, JobHandler]:
    result = dict(handlers(store, settings, gateway(settings), runtime))

    def open_mailbox() -> tuple[Any, Callable[[], None]]:
        session = connect_outlook(True)
        return session.mailbox(), session.close

    # 가져오기 시작일은 묶음마다 다시 읽어 설정을 바꾸면 진행 중인 읽기도 다음 묶음부터 따른다.
    cutoff = partial(load_cutoff, store.config)
    result[PST_CAPTURE] = PstCaptureJob(store.blobs, batch_size=1, cutoff=cutoff)
    result[COM_CAPTURE] = ComCaptureJob(store.blobs, open_mailbox, chunk=1, cutoff=cutoff)
    result[FIRST_BATCH] = FirstBatchJob(store.blobs, open_mailbox, cutoff=cutoff)
    return result


def enqueue(
    store: Store,
    kind: str,
    source_ids: Sequence[int] | None = None,
    *,
    steps: Sequence[tuple[str, dict[str, Any]]] | None = None,
    params: dict[str, Any] | None = None,
    exclusive: bool = False,
) -> int | None:
    """빌드를 큐에 넣는다. `exclusive`면 같은 종류가 대기·진행·일시정지 중일 때 `BuildExistsError`를 낸다.

    확인과 넣기는 한 쓰기 트랜잭션(BEGIN IMMEDIATE)이라 같은 요청이 겹쳐도 하나만 들어간다.
    """
    if kind not in {
        "initial",
        "pst_add",
        "retry",
        "rebuild_index",
        "rules",
        QUOTE_REPARSE,
        THREAD_MERGE_REFRESH,
        *RUN_KINDS,
    }:
        raise ValueError("지원하지 않는 빌드 종류")
    if kind in RUN_KINDS:
        with store.batch() as conn:
            waiting = conn.execute(
                "SELECT id FROM build WHERE state='paused' AND pause_reason='gpu_busy'"
                " ORDER BY created_at,id LIMIT 1"
            ).fetchone()
            if waiting:
                conn.execute(
                    "UPDATE build SET state='queued',pause_reason=NULL,error=NULL WHERE id=?", (waiting[0],)
                )
                if kind == "hourly":
                    conn.execute("DELETE FROM setting WHERE key='schedule.hourly_skipped'")
                return int(waiting[0])
        if kind == "hourly":
            with store.batch() as conn:
                blocking = conn.execute(
                    "SELECT id FROM build WHERE state IN ('queued','running','paused','failed')"
                    " ORDER BY created_at,id LIMIT 1"
                ).fetchone()
                if blocking:
                    previous = conn.execute(
                        "SELECT value FROM setting WHERE key='schedule.hourly_skipped'"
                    ).fetchone()
                    value = {
                        "count": (json.loads(previous[0])["count"] if previous else 0) + 1,
                        "last_at": now_utc(),
                        "build_id": blocking[0],
                    }
                    conn.execute(
                        "INSERT INTO setting(key,value) VALUES ('schedule.hourly_skipped',?)"
                        " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (json.dumps(value),),
                    )
                    return None
        existing = store.writer.execute(
            "SELECT id,params FROM build WHERE kind=? AND state IN ('queued','running') ORDER BY id LIMIT 1",
            (kind,),
        ).fetchone()
        if existing and (params or {}).get("ai_now"):
            # 지금 AI 정리: AI 정리 단계를 아직 붙이지 않은 같은 실행이면 그 실행을 올린다. 이미 붙였다면
            # 그 단계는 시간대를 따르므로 뒤에 새 실행을 넣는다(가져오기 초기화 설계 2절).
            started = store.writer.execute(
                "SELECT 1 FROM build_step WHERE build_id=? AND kind='interpretation.recent'",
                (existing["id"],),
            ).fetchone()
            if not started:
                with store.batch() as conn:
                    conn.execute(
                        "UPDATE build SET params=json_set(params,'$.ai_now',json('true')) WHERE id=?",
                        (existing["id"],),
                    )
                return int(existing["id"])
        elif existing:
            return int(existing["id"])
    options = dict(params or {})
    if steps is None:
        steps = []
        if kind == "rules":
            steps = [
                ("triage.classify", {"reapply": True}),
                ("ingestion.okf_render", {}),
                ("search.index", {}),
            ]
        elif kind in RUN_KINDS:
            if kind != "hourly":
                steps.extend(
                    (PENDING_PST, {"source_id": row[0]})
                    for row in store.writer.execute(
                        "SELECT id FROM source WHERE kind='pst' AND status='pending_locked' ORDER BY id"
                    )
                )
            steps.extend(
                (
                    OUTLOOK_SYNC,
                    {
                        "source_id": row[0],
                        "mode": "incremental" if kind == "hourly" else "full",
                        "allow_launch": kind != "hourly",
                    },
                )
                for row in store.writer.execute(
                    "SELECT DISTINCT s.id FROM source s JOIN folder f ON f.source_id=s.id"
                    " WHERE s.kind='outlook' AND s.status='active' AND f.watched=1 ORDER BY s.id"
                )
            )
            options.update(wave_mode=True, wave_size=WAVE_SIZES[kind], wave_scope=2)
            steps.extend(_wave_steps(WAVE_SIZES[kind], 1))
        elif kind != "rebuild_index":
            capture: list[tuple[str, dict[str, Any]]] = []
            for row in store.writer.execute(
                "SELECT id, kind FROM source WHERE status != 'unregistered' ORDER BY id"
            ):
                if source_ids is not None and row["id"] not in source_ids:
                    continue
                if row["kind"] == "pst":
                    capture.append((PST_CAPTURE, {"source_id": row["id"]}))
            for row in store.writer.execute(
                "SELECT DISTINCT s.id FROM source s JOIN folder f ON f.source_id=s.id"
                " WHERE s.kind='outlook' AND s.status='active' AND f.watched=1 ORDER BY s.id"
            ):
                capture.append(
                    (COM_CAPTURE, {"source_id": row["id"], "mode": "full", "fetch_limit": 2147483647})
                )
            if kind == "initial" and capture:
                # 원본 전체를 기다리지 않고 최신 첫 배치만 먼저 읽는다. 나머지 원본은 물결 뒤에 읽는다
                # (초기 구축 설계 "초기 적재는 첫 배치 원본만 먼저 가져온다", 2026-11-30).
                steps.append((FIRST_BATCH, {"size": WAVE_SIZES[kind]}))
                options["rest_capture"] = [[name, arguments] for name, arguments in capture]
            else:
                steps.extend(capture)
            if kind in {"initial", "pst_add"}:
                options.update(wave_mode=True, wave_size=WAVE_SIZES[kind], wave_scope=2)
                if kind == "initial":
                    # 초기 적재는 첫 배치로 검색을 열고 끝낸다. 남은 메일은 다음 정기 실행이 이어 받는다.
                    options["max_waves"] = 1
                steps.extend(_wave_steps(WAVE_SIZES[kind], 1))
            else:
                steps.extend((name, {}) for name in PIPELINE)
        else:
            steps.append(("search.index", {}))
    with store.batch() as conn:
        if exclusive:
            active = conn.execute(
                "SELECT id FROM build WHERE kind=? AND state IN ('queued','running','paused')"
                " ORDER BY id LIMIT 1",
                (kind,),
            ).fetchone()
            if active:
                raise BuildExistsError(int(active[0]))
        if kind == "hourly":
            conn.execute("DELETE FROM setting WHERE key='schedule.hourly_skipped'")
        return enqueue_steps(conn, kind, steps, options)


def enqueue_steps(
    conn: sqlite3.Connection, kind: str, steps: Sequence[tuple[str, dict[str, Any]]], params: dict[str, Any]
) -> int:
    bid = conn.execute(
        "INSERT INTO build(kind,state,params,created_at) VALUES (?,'queued',?,?)",
        (kind, json.dumps(params), now_utc()),
    ).lastrowid
    if bid is None:
        raise RuntimeError("빌드 번호를 받지 못했습니다")
    for seq, (name, arguments) in enumerate(steps):
        conn.execute(
            "INSERT INTO build_step(build_id,seq,kind,params) VALUES (?,?,?,?)",
            (bid, seq, name, json.dumps(arguments)),
        )
    return bid


def _build_options(conn: sqlite3.Connection, bid: int) -> dict[str, Any]:
    options: dict[str, Any] = json.loads(
        conn.execute("SELECT params FROM build WHERE id=?", (bid,)).fetchone()[0]
    )
    return options


@contextmanager
def _snapshot(store: Store) -> Iterator[sqlite3.Connection]:
    """오래 걸리는 조회를 위한 읽기 스냅샷. 쓰기 잠금을 잡지 않아 요청 쪽 쓰기가 기다리지 않는다."""
    with closing(store.reader()) as reader:
        reader.execute("BEGIN")
        yield reader


def _locked(store: Store, step: sqlite3.Row) -> bool:
    source_id = json.loads(step["params"]).get("source_id")
    row = store.writer.execute("SELECT status FROM source WHERE id=?", (source_id,)).fetchone()
    return row is not None and row[0] == "pending_locked"


def resume(store: Store, bid: int) -> None:
    with store.batch() as conn:
        row = conn.execute("SELECT state FROM build WHERE id=?", (bid,)).fetchone()
        if row is None:
            raise LookupError("빌드를 찾을 수 없습니다")
        if row[0] not in {"paused", "failed"}:
            raise ValueError("일시정지 또는 실패한 빌드만 재개할 수 있습니다")
        conn.execute("UPDATE build SET state='queued', error=NULL,pause_reason=NULL WHERE id=?", (bid,))


def cancel_build(store: Store, bid: int, settings: Settings) -> None:
    """작업 경계에서 취소를 저장한다. 처리한 데이터·진행 위치·완료 작업은 보존한다.

    요청 쪽과 작업 스레드가 같은 취소를 함께 확정할 수 있어 이미 취소된 빌드는 그대로 둔다.
    """
    with store.batch() as conn:
        row = conn.execute("SELECT kind,state FROM build WHERE id=?", (bid,)).fetchone()
        if row is None:
            raise LookupError("빌드를 찾을 수 없습니다")
        if row["state"] == "cancelled":
            return
        if row["kind"] == "rebuild_index" or row["state"] not in {"queued", "running", "paused", "failed"}:
            raise ValueError("대기·진행·일시정지·실패한 가져오기만 취소할 수 있습니다")
        now = now_utc()
        conn.execute(
            "UPDATE job SET state='failed',params=json_set(params,'$.cancelled',json('true')),"  # noqa: S608 -- 고정 SQL
            " error=NULL,pause_requested=0,finished_at=:now WHERE state!='done' AND id IN ("
            + BUILD_JOBS
            + ")",
            {"bid": bid, "now": now},
        )
        conn.execute(
            "UPDATE build SET state='cancelled',finished_at=?,pause_reason=NULL,error=NULL WHERE id=?",
            (now, bid),
        )
    if row["kind"] in RUN_KINDS:
        log_run(settings, row["kind"], "cancelled", processed_count(store, bid))


class BuildWorker:
    def __init__(
        self,
        settings: Settings,
        factory: Factory = default_handlers,
        *,
        runtime: SearchRuntime | None = None,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        self.settings, self.factory = settings, factory
        self.runtime = runtime
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._pauses: set[int] = set()
        self._cancels: set[int] = set()
        # 빌드 상태 저장과 멈춤·취소·재개의 순서를 맞춘다. DB에 쓰는 동안 쥐므로 몇 초씩 걸릴 수 있다.
        self._guard = threading.RLock()
        # 메모리 값만 다루는 짧은 잠금. 이벤트 루프가 부르는 것(사용 기록·상태 확인)은 이것만 쓴다
        # (응답성 지침). 이 잠금을 쥔 채 `_guard`를 잡거나 DB·파일을 쓰지 않는다.
        self._memory = threading.RLock()
        self._thread: threading.Thread | None = None
        self._commands: queue.Queue[Callable[[Store], None]] = queue.Queue()
        self._gpu_lease: GpuLease | None = None
        self._gpu_bid: int | None = None
        self._clock = clock
        self._last_activity: float | None = None
        self._resume_override = False

    def activity(self) -> None:
        with self._memory:
            self._last_activity = self._clock()
            self._resume_override = False
        self.wake()

    def _active(self) -> bool:
        with self._memory:
            return (
                not self._resume_override
                and self._last_activity is not None
                and self._clock() - self._last_activity < 600
            )

    def user_started(self) -> None:
        """사용자가 방금 직접 적재를 시작했다(PST 추가·적재 시작). 그 전의 사용 기록으로 멈추지 않는다.

        다음 사용(메일함·검색·질문)이 오면 지금처럼 다시 자동 일시중지한다(v1.2 파일럿 e2e, 2026-11-26).
        """
        self._override_activity()
        self.wake()

    def _override_activity(self) -> None:
        with self._memory:
            self._resume_override = True

    def resume_now(self, store: Store) -> None:
        self._override_activity()
        with store.batch() as conn:
            conn.execute(
                "UPDATE build SET state='queued',pause_reason=NULL WHERE state='paused'"
                " AND pause_reason='user_active'"
            )
        self.wake()

    def activity_status(self) -> dict[str, Any]:
        with self._memory:
            return {
                "active": self._active(),
                "resume_in_seconds": max(0, int(600 - (self._clock() - self._last_activity)))
                if self._active() and self._last_activity is not None
                else 0,
            }

    def gpu_waiting(self, bid: int) -> dict[str, float | str] | None:
        with self._memory:
            lease = self._gpu_lease
            matched = lease is not None and self._gpu_bid == bid
        if not matched or lease is None:
            return None
        waiting = lease.waiting
        return dict(waiting) if waiting is not None else None

    def write_now(self, action: Callable[[Store], T]) -> T:
        """요청 쪽 스레드에서 자기 연결의 짧은 트랜잭션으로 바로 쓰고 적재 스레드를 깨운다.

        적재 스레드는 LLM·임베딩·파일 읽기를 쓰기 트랜잭션 밖에서 하고, 이 쓰기가 기다리는 동안 다음
        트랜잭션을 열지 않고 양보한다(`Store(background=True)`). 그래도 적재 트랜잭션 하나가 잠금 대기
        시간(5초)을 넘기면 sqlite3.OperationalError가 나며, 호출한 쪽이 execute로 넘긴다.
        """
        store = Store(self.settings.data_dir, config=config_store(self.settings.config_dir))
        try:
            return action(store)
        finally:
            store.close()
            self.wake()

    def request_resume(self, store: Store, bid: int) -> str:
        """재개 요청. 아직 멈추기 전(일시정지하는 중)이면 메모리의 멈춤 요청만 철회한다.

        완료·일시정지 저장과 같은 잠금으로 상태를 확인한다. 잠금을 놓은 뒤 작업 스레드가 철회 전에 본
        요청으로 멈추려 하면 `_paused`가 철회를 보고 running을 유지한다.
        """
        with self._guard:
            if bid in self._cancels:
                raise ValueError("취소 중인 빌드는 재개할 수 없습니다")
            row = store.writer.execute("SELECT state FROM build WHERE id=?", (bid,)).fetchone()
            if row is None:
                raise LookupError("빌드를 찾을 수 없습니다")
            withdrawn = row[0] in {"queued", "running"}
            if withdrawn and not (bid in self._pauses or self._active()):
                raise ValueError("일시정지 또는 실패한 빌드만 재개할 수 있습니다")
            self._pauses.discard(bid)
            self._override_activity()
        if withdrawn:
            self.wake()
            return "withdrawn"
        resume(store, bid)
        self.wake()
        return "queued"

    def execute(self, action: Callable[[Store], T]) -> Future[T]:
        """적재 스레드 연결이 꼭 필요한 일을 넘긴다.

        항목 사이·GPU 대기·Outlook 대기·LLM 응답 대기 중(쓰기 트랜잭션 밖)에 실행한다.
        """
        future: Future[T] = Future()

        def command(store: Store) -> None:
            if future.set_running_or_notify_cancel():
                try:
                    future.set_result(action(store))
                except Exception as exc:
                    future.set_exception(exc)

        self._commands.put(command)
        self.wake()
        return future

    def _drain(self, store: Store) -> None:
        while True:
            try:
                command = self._commands.get_nowait()
            except queue.Empty:
                break
            command(store)

    def start(self) -> None:
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="mailmgr-build", daemon=False)
        self._thread.start()

    def wake(self) -> None:
        self._wake.set()

    def pause(self, bid: int) -> None:
        # 묶음이 DB 쓰기 잠금을 갖고 있어도 즉시 멈춤 요청을 받을 수 있다.
        with self._guard:
            self._pauses.add(bid)
        self.wake()

    def pausing(self, bid: int) -> bool:
        # 화면 표시용이라 `_guard`를 기다리지 않는다(집합 포함 확인은 그 자체로 원자적이다).
        return bid not in self._cancels and (bid in self._pauses or self._active())

    def cancel(self, bid: int) -> None:
        with self._guard:
            self._cancels.add(bid)
        self.wake()

    def request_cancel(self, store: Store, bid: int) -> str:
        # 완료·일시정지 저장과 같은 잠금으로 검증한다. 읽기 직후 상태가 끝나는 경쟁을 막는다.
        with self._guard:
            row = store.writer.execute("SELECT kind,state FROM build WHERE id=?", (bid,)).fetchone()
            if row is None:
                raise LookupError("빌드를 찾을 수 없습니다")
            if row["kind"] == "rebuild_index" or row["state"] not in {
                "queued",
                "running",
                "paused",
                "failed",
            }:
                raise ValueError("대기·진행·일시정지·실패한 가져오기만 취소할 수 있습니다")
            self.cancel(bid)
            return str(row["state"])

    def cancelling(self, bid: int) -> bool:
        # 화면 표시용이라 `_guard`를 기다리지 않는다. 바꾸는 쪽(request_*)이 잠금 안에서 다시 확인한다.
        return bid in self._cancels

    def finish_cancel(self, store: Store, bid: int) -> None:
        try:
            cancel_build(store, bid, self.settings)
        finally:
            with self._guard:
                self._cancels.discard(bid)
                self._pauses.discard(bid)

    def clear_pause(self, bid: int) -> None:
        with self._guard:
            self._pauses.discard(bid)
            self._override_activity()

    def close(self) -> None:
        self._stop.set()
        self.wake()
        if self._thread is not None:
            self._thread.join()

    def _requested(self, bid: int) -> bool:
        with self._guard:
            return self._stop.is_set() or bid in self._cancels or bid in self._pauses or self._active()

    def _loop(self) -> None:
        # 적재 스레드는 묶음 트랜잭션을 이어 열므로 요청 쪽 쓰기가 기다리면 양보한다(쓰기 잠금 공정성).
        store = Store(self.settings.data_dir, config=config_store(self.settings.config_dir), background=True)
        try:
            follow_chat_purges(store, open_chat_store(store.data_dir, store.config.config_dir))
            with store.batch() as conn:
                conn.execute(
                    "UPDATE build SET state='queued',pause_reason=NULL WHERE state='paused'"
                    " AND pause_reason='user_active'"
                )
            while not self._stop.is_set():
                self._wake.clear()
                self._drain(store)
                try:
                    if not self.run_next(store):
                        self._wake.wait(1)
                except Exception:
                    logging.getLogger(__name__).exception("", extra={"safe_event": "build_thread_exception"})
                    self._wake.wait(1)
        finally:
            store.close()

    def run_next(self, store: Store) -> bool:
        if (
            not self._active()
            and store.writer.execute(
                "SELECT 1 FROM build WHERE state='paused' AND pause_reason='user_active' LIMIT 1"
            ).fetchone()
        ):
            with store.batch() as conn:
                conn.execute(
                    "UPDATE build SET state='queued',pause_reason=NULL WHERE state='paused'"
                    " AND pause_reason='user_active'"
                )
        row = store.writer.execute(
            "SELECT * FROM build WHERE state IN ('running','queued')"
            " ORDER BY CASE state WHEN 'running' THEN 0 ELSE 1 END, id LIMIT 1"
        ).fetchone()
        if row is None:
            return False
        bid = int(row["id"])
        owner = threading.get_ident()
        jobs: Mapping[str, JobHandler] = {}
        try:
            with store.batch() as conn:
                # 요청 쪽이 방금 취소를 확정했으면 다시 running으로 되살리지 않는다.
                if not conn.execute(
                    "UPDATE build SET state='running' WHERE id=? AND state IN ('queued','running')", (bid,)
                ).rowcount:
                    return True
                if row["kind"] == "rebuild_index" and not row["prepared"]:
                    clear_index(conn)
                    conn.execute("DELETE FROM setting WHERE key IN ('embedding.model','embedding.dim')")
                    conn.execute(
                        "INSERT INTO setting VALUES ('embedding.model', ?)",
                        (json.dumps(json.loads(row["params"])["model"]),),
                    )
                    conn.execute("UPDATE build SET prepared=1 WHERE id=?", (bid,))
            if self._boundary(store, bid):
                self._paused(store, bid)
                return True
            jobs = (
                default_handlers(store, self.settings, self.runtime)
                if self.factory is default_handlers
                else self.factory(store, self.settings)
            )
            runner = JobRunner(store, jobs)
            lease = getattr(jobs.get("search.index"), "lease", None)
            if isinstance(lease, GpuLease):
                with self._memory:
                    self._gpu_lease, self._gpu_bid = lease, bid
                lease.configure_wait(
                    timeout=600 if row["kind"] == "hourly" else 1800,
                    # GPU 자리 대기 중에도 대기열을 비운다(쓰기 트랜잭션 안이면 비우지 않는다).
                    # 적재 스레드의 연결은 그 스레드에서만 쓴다.
                    stop_requested=lambda: (
                        self._boundary(store, bid) if threading.get_ident() == owner else self._requested(bid)
                    ),
                )
            for step in store.writer.execute(
                "SELECT * FROM build_step WHERE build_id=? ORDER BY seq", (bid,)
            ).fetchall():
                if self._boundary(store, bid):
                    self._paused(store, bid)
                    return True
                jid = step["job_id"]
                if step["kind"] in {OUTLOOK_SYNC, PENDING_PST}:
                    state = run_capture_step(store, runner, step, lambda: self._boundary(store, bid))
                else:
                    arguments = json.loads(step["params"])
                    if "wave" in arguments:
                        key = str(arguments["wave"])
                        # 남은 메일을 모두 훑는 조회라 쓰기 트랜잭션 전에 한다. 빌드 설정은 요청 쪽도 고치므로
                        # (지금 AI 정리) 트랜잭션 안에서 다시 읽어 고른 메일만 더한다.
                        picked: list[int] = []
                        options = _build_options(store.writer, bid)
                        if key not in options.get("wave_mail_ids", {}):
                            size = int(options.get("wave_size", WAVE_SIZES[row["kind"]]))
                            cutoff = load_cutoff(store.config)
                            current_skip = skip_rule(store.config)
                            with _snapshot(store) as reader:
                                picked = (
                                    pending_pipeline(reader, size, cutoff, skip=current_skip)
                                    if current_skip.extensions
                                    else pending_pipeline(reader, size, cutoff)
                                )
                        with store.batch() as conn:
                            options = _build_options(conn, bid)
                            selected = options.setdefault("wave_mail_ids", {})
                            if key not in selected:
                                selected[key] = picked
                                conn.execute(
                                    "UPDATE build SET params=? WHERE id=?", (json.dumps(options), bid)
                                )
                                conn.execute(
                                    "UPDATE build_step SET params=json_set(params,'$.mail_ids',json(?))"
                                    " WHERE build_id=? AND json_extract(params,'$.wave')=?",
                                    (json.dumps(selected[key]), bid, arguments["wave"]),
                                )
                            step = conn.execute(
                                "SELECT * FROM build_step WHERE id=?", (step["id"],)
                            ).fetchone()
                    if jid is None:
                        if "wave_limit" in json.loads(
                            step["params"]
                        ) and "wave_total_mails" not in _build_options(store.writer, bid):
                            with _snapshot(store) as reader:
                                total = pending_pipeline_count(
                                    reader,
                                    cutoff=load_cutoff(store.config),
                                    skip=skip_rule(store.config),
                                )
                            with store.batch() as conn:
                                options = _build_options(conn, bid)
                                options["wave_total_mails"] = total
                                conn.execute(
                                    "UPDATE build SET params=? WHERE id=?", (json.dumps(options), bid)
                                )
                        jid = runner.submit(step["kind"], json.loads(step["params"]))
                        with store.batch() as conn:
                            conn.execute("UPDATE build_step SET job_id=? WHERE id=?", (jid, step["id"]))
                    if step["kind"] == "triage.classify":
                        # 초기화 뒤 직접 고친 결정·답한 판단 요청을 판정 전에 같은 메일에 다시 잇는다.
                        with store.batch() as conn:
                            relink(conn)
                        if store.writer.execute("SELECT 1 FROM reset_mail_key LIMIT 1").fetchone():
                            with closing(open_chat_store(store.data_dir, store.config.config_dir)) as chat:
                                relink_chat(chat, store.writer)
                    state = runner.run(jid, stop_requested=lambda: self._boundary(store, bid))
                    if step["kind"] == "interpretation.recent":
                        with store.batch() as conn:
                            checkpoint = conn.execute(
                                "SELECT cursor FROM job_checkpoint WHERE job_id=?", (jid,)
                            ).fetchone()
                            result = (json.loads(checkpoint[0]) or {}) if checkpoint else {}
                            result.pop("after", None)
                            conn.execute(
                                "UPDATE build_step SET result=? WHERE id=?",
                                (json.dumps(result), step["id"]),
                            )
                if state == JobState.PAUSED:
                    reason = runner._load(jid)["error"] if jid else None
                    self._paused(store, bid, reason="gpu_busy" if reason == "gpu_busy" else None)
                    return True
                if self._boundary(store, bid):
                    self._paused(store, bid)
                    return True
                if state == JobState.FAILED and step["kind"] == PST_CAPTURE and _locked(store, step):
                    # Outlook이 연 PST는 잠겨 있다. 빌드는 멈추지 않고 그 PST만 건너뛴다(야간에 다시 읽음).
                    with store.batch() as conn:
                        conn.execute(
                            "UPDATE build_step SET result=? WHERE id=?",
                            (json.dumps({"path": "locked"}), step["id"]),
                        )
                    continue
                if state == JobState.FAILED:
                    self._failed(
                        store, bid, "단계 실행에 실패했습니다. 연결과 가져올 곳을 확인한 뒤 다시 시도하세요."
                    )
                    return True
            if self._boundary(store, bid):
                self._paused(store, bid)
                return True
            if self._next_wave(store, bid):
                return True
            with self._guard:
                if bid in self._cancels:
                    self.finish_cancel(store, bid)
                else:
                    with store.batch() as conn:
                        conn.execute(
                            "UPDATE build SET state='done',finished_at=?,error=NULL WHERE id=?",
                            (now_utc(), bid),
                        )
        except Exception:
            logging.getLogger(__name__).exception(
                "", extra={"safe_event": "build_exception", "build_id": bid}
            )
            self._failed(store, bid, "빌드를 시작하지 못했습니다. 설정과 가져올 곳을 확인하세요.")
        finally:
            with self._memory:
                self._gpu_lease, self._gpu_bid = None, None
            for handler in jobs.values():
                close = getattr(handler, "close", None)
                if close:
                    close()
            if self.runtime is not None:
                self.runtime.release_build()
            final = store.writer.execute("SELECT state FROM build WHERE id=?", (bid,)).fetchone()[0]
            if (
                final == "paused"
                and store.writer.execute("SELECT pause_reason FROM build WHERE id=?", (bid,)).fetchone()[0]
                == "gpu_busy"
            ):
                log_run(self.settings, row["kind"], "gpu_busy")
            if row["kind"] == "nightly" and final == "done" and self.runtime is not None:
                try:
                    with closing(open_eval_store(store.data_dir, store.config.config_dir)) as evaluation:
                        self.runtime.evaluate_if_changed(store, evaluation)
                except Exception as exc:
                    # 평가 실패는 수집 완료를 되돌리지 않는다. 다음 야간 실행에서 재시도한다.
                    logging.getLogger(__name__).warning("검색 평가 실행 실패: %s", type(exc).__name__)
            if row["kind"] in RUN_KINDS and final in {"done", "failed"}:
                log_run(self.settings, row["kind"], final, processed_count(store, bid))
        return True

    @staticmethod
    def _next_wave(store: Store, bid: int) -> bool:
        """완료한 물결과 다음 단계 목록을 함께 저장한다. 중단해도 같은 물결을 두 번 만들지 않는다.

        남은 메일 수는 모든 메일을 훑어 세므로 쓰기 트랜잭션 전에 읽는다. 처리 완료 표시는 이 스레드만 쓰고,
        그 사이 요청 쪽이 바꾼 판정은 트랜잭션 직후에 바꾼 것과 같이 다음 실행이 이어 받는다.
        """
        options = _build_options(store.writer, bid)
        if not options.get("wave_mode") or options.get("waves_done"):
            return False
        cutoff = load_cutoff(store.config)
        with _snapshot(store) as reader:
            current_skip = skip_rule(store.config)
            has_pending = (
                pending_pipeline(reader, 1, cutoff, skip=current_skip)
                if current_skip.extensions
                else pending_pipeline(reader, 1, cutoff)
            )
            pending = (
                (
                    pending_pipeline_count(reader, cutoff=cutoff, skip=current_skip)
                    if current_skip.extensions
                    else pending_pipeline_count(reader, cutoff=cutoff)
                )
                if has_pending
                else 0
            )
        with store.batch() as conn:
            row = conn.execute("SELECT kind,params,created_at FROM build WHERE id=?", (bid,)).fetchone()
            options = json.loads(row["params"])
            if not options.get("wave_mode") or options.get("waves_done"):
                return False
            initial = row["kind"] in {"initial", "pst_add"}
            if initial:
                options["usable"] = True
            options["waves_completed"] = options.get("waves_completed", 0) + 1
            if initial and options["waves_completed"] == 1:
                conn.execute(
                    "UPDATE build_step SET result=? WHERE build_id=?"
                    " AND seq=(SELECT MAX(seq) FROM build_step WHERE build_id=?)",
                    (json.dumps({"usable": True}), bid, bid),
                )
            options["completed_mails"] = sum(len(ids) for ids in options.get("wave_mail_ids", {}).values())
            size = int(options.get("wave_size", WAVE_SIZES[row["kind"]]))
            # 정한 배치 수를 다 써도, 적재 중 새로 생긴 메일(인용 복원 메일 등)이 첫 배치 한도 안에 들면
            # 같은 빌드에서 이어 처리한다. 그렇지 않으면 "다음 정기 실행"까지 검색되지 않는다
            # (2026-11-26 파일럿 e2e).
            fits_first_batch = "max_waves" in options and options["completed_mails"] + pending <= size
            if pending and (options["waves_completed"] < options.get("max_waves", 2**31) or fits_first_batch):
                steps = _wave_steps(
                    options.get("wave_size", WAVE_SIZES[row["kind"]]), options["waves_completed"] + 1
                )
            else:
                options["waves_done"] = True
                interpretation_params: dict[str, Any] | None = (
                    {"ignore_window": True} if options.get("ai_now") else {}
                )
                if row["kind"] == "hourly":
                    at = datetime.now().astimezone()
                    # 50분 작업 한도 안에 이미 시작한 해석과 재색인을 마칠 시간을 남긴다.
                    stop_at = datetime.fromisoformat(row["created_at"]).astimezone() + timedelta(minutes=35)
                    interpretation_params = (
                        {"stop_at": stop_at.isoformat()}
                        if at < stop_at and hourly_window_open(store.config, at)
                        else None
                    )
                if interpretation_params is None or "max_waves" in options:
                    # 처음 가져오기의 나머지 원본 읽기. 처리는 다음 정기 실행에 맡긴다.
                    steps = [
                        (str(name), dict(arguments)) for name, arguments in options.get("rest_capture", [])
                    ]
                else:
                    steps = [
                        ("interpretation.recent", interpretation_params),
                        ("interpretation.signatures", interpretation_params),
                        ("interpretation.person_cards", interpretation_params),
                        ("ingestion.okf_render", {}),
                        ("search.index", {}),
                    ]
            seq = int(
                conn.execute("SELECT MAX(seq)+1 FROM build_step WHERE build_id=?", (bid,)).fetchone()[0]
            )
            for offset, (name, arguments) in enumerate(steps):
                conn.execute(
                    "INSERT INTO build_step(build_id,seq,kind,params) VALUES (?,?,?,?)",
                    (bid, seq + offset, name, json.dumps(arguments)),
                )
            conn.execute("UPDATE build SET params=? WHERE id=?", (json.dumps(options), bid))
        return bool(steps)

    def _boundary(self, store: Store, bid: int) -> bool:
        """멈춤 확인. 항목 사이·GPU 대기·Outlook 대기·LLM 대기 중에 불리며 대기열도 비운다.

        쓰기 트랜잭션 안(기존 묶음의 GPU 대기 등)에서는 대기열 명령이 트랜잭션을 열 수 없어 비우지 않는다.
        """
        if not store.writer.in_transaction:
            self._drain(store)
        return (
            self._requested(bid)
            or store.writer.execute("SELECT state FROM build WHERE id=?", (bid,)).fetchone()[0] == "cancelled"
        )

    def _failed(self, store: Store, bid: int, error: str) -> None:
        with self._guard:
            if bid in self._cancels:
                self.finish_cancel(store, bid)
            else:
                with store.batch() as conn:
                    conn.execute("UPDATE build SET state='failed',error=? WHERE id=?", (error, bid))

    def _paused(self, store: Store, bid: int, *, reason: str | None = None) -> None:
        with self._guard:
            if bid in self._cancels:
                self.finish_cancel(store, bid)
                return
            if (
                store.writer.execute("SELECT state FROM build WHERE id=?", (bid,)).fetchone()[0]
                == "cancelled"
            ):
                return
            # 사용 기록은 `_guard` 밖에서도 바뀌므로 한 번만 읽어 판단과 사유가 어긋나지 않게 한다.
            active = self._active()
            if reason is None and not (self._stop.is_set() or bid in self._pauses or active):
                # 멈추는 사이 재개로 멈춤 요청이 철회됐다. running을 유지해 다음 차례에 이어 한다.
                return
            reason = "user" if bid in self._pauses else "user_active" if active else reason
            # 정상 서버 종료도 재기동 때 자동으로 이어 하도록 running을 유지한다.
            with store.batch() as conn:
                conn.execute(
                    "UPDATE build SET state=?,pause_reason=? WHERE id=?",
                    ("running" if self._stop.is_set() else "paused", reason, bid),
                )
