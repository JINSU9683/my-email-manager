"""한 작업 스레드가 영속 빌드 큐를 차례로 실행한다. SQLite 연결은 스레드마다 따로 연다."""

from __future__ import annotations

import json
import logging
import queue
import sqlite3
import threading
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import Future
from time import monotonic
from typing import Any, TypeVar

from mailmgr.app.assembly import gateway, handlers
from mailmgr.app.build.runs import OUTLOOK_SYNC, PENDING_PST, RUN_KINDS, log_run, run_capture_step
from mailmgr.app.build.waves import pending_pipeline, pending_pipeline_count
from mailmgr.app.config import Settings
from mailmgr.app.search_runtime import SearchRuntime
from mailmgr.core.config import config_store
from mailmgr.core.jobs import GpuLease, JobHandler, JobRunner, JobState
from mailmgr.core.store import Store, now_utc
from mailmgr.features.ingestion.adapters.outlook_com import connect_outlook
from mailmgr.features.ingestion.com_job import COM_CAPTURE, ComCaptureJob
from mailmgr.features.ingestion.pst_job import PST_CAPTURE, PstCaptureJob
from mailmgr.features.search.service import clear_index

PIPELINE = (
    "ingestion.normalize",
    "triage.classify",
    "attachments.extract",
    "attachments.office",
    "interpretation.recent",
    "ingestion.okf_render",
    "search.index",
)
WAVE_PIPELINE = tuple(name for name in PIPELINE if name != "interpretation.recent")
WAVE_SIZES = {"initial": 200, "pst_add": 200, "hourly": 50, "nightly": 200, "sync": 200}
Factory = Callable[[Store, Settings], Mapping[str, JobHandler]]
T = TypeVar("T")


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

    result[PST_CAPTURE] = PstCaptureJob(store.blobs, batch_size=1)
    result[COM_CAPTURE] = ComCaptureJob(store.blobs, open_mailbox, chunk=1)
    return result


def enqueue(
    store: Store,
    kind: str,
    source_ids: Sequence[int] | None = None,
    *,
    steps: Sequence[tuple[str, dict[str, Any]]] | None = None,
    params: dict[str, Any] | None = None,
) -> int | None:
    if kind not in {"initial", "pst_add", "retry", "rebuild_index", "rules", *RUN_KINDS}:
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
            "SELECT id FROM build WHERE kind=? AND state IN ('queued','running') ORDER BY id LIMIT 1", (kind,)
        ).fetchone()
        if existing:
            return int(existing[0])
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
            for row in store.writer.execute(
                "SELECT id, kind FROM source WHERE status != 'unregistered' ORDER BY id"
            ):
                if source_ids is not None and row["id"] not in source_ids:
                    continue
                if row["kind"] == "pst":
                    steps.append((PST_CAPTURE, {"source_id": row["id"]}))
            for row in store.writer.execute(
                "SELECT DISTINCT s.id FROM source s JOIN folder f ON f.source_id=s.id"
                " WHERE s.kind='outlook' AND s.status='active' AND f.watched=1 ORDER BY s.id"
            ):
                steps.append(
                    (COM_CAPTURE, {"source_id": row["id"], "mode": "full", "fetch_limit": 2147483647})
                )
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
        if kind == "hourly":
            conn.execute("DELETE FROM setting WHERE key='schedule.hourly_skipped'")
        bid = conn.execute(
            "INSERT INTO build(kind,state,params,created_at) VALUES (?,'queued',?,?)",
            (kind, json.dumps(options), now_utc()),
        ).lastrowid
        if bid is None:
            raise RuntimeError("빌드 번호를 받지 못했습니다")
        for seq, (name, arguments) in enumerate(steps):
            conn.execute(
                "INSERT INTO build_step(build_id,seq,kind,params) VALUES (?,?,?,?)",
                (bid, seq, name, json.dumps(arguments)),
            )
    return bid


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
        self._guard = threading.Lock()
        self._thread: threading.Thread | None = None
        self._commands: queue.Queue[Callable[[Store], None]] = queue.Queue()
        self._gpu_lease: GpuLease | None = None
        self._gpu_bid: int | None = None
        self._clock = clock
        self._last_activity: float | None = None
        self._resume_override = False

    def activity(self) -> None:
        with self._guard:
            self._last_activity = self._clock()
            self._resume_override = False
        self.wake()

    def _active(self) -> bool:
        return (
            not self._resume_override
            and self._last_activity is not None
            and self._clock() - self._last_activity < 600
        )

    def resume_now(self, store: Store) -> None:
        with self._guard:
            self._resume_override = True
        with store.batch() as conn:
            conn.execute(
                "UPDATE build SET state='queued',pause_reason=NULL WHERE state='paused'"
                " AND pause_reason='user_active'"
            )
        self.wake()

    def activity_status(self) -> dict[str, Any]:
        with self._guard:
            return {
                "active": self._active(),
                "resume_in_seconds": max(0, int(600 - (self._clock() - self._last_activity)))
                if self._active() and self._last_activity is not None
                else 0,
            }

    def gpu_waiting(self, bid: int) -> dict[str, float | str] | None:
        lease = self._gpu_lease
        return lease.waiting if lease is not None and self._gpu_bid == bid else None

    def execute(self, action: Callable[[Store], T]) -> Future[T]:
        """묶음 경계에서 실행한다. HTTP 루프가 긴 SQLite 쓰기 잠금을 기다리며 멈추지 않게 한다."""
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
        with self._guard:
            return bid in self._pauses or self._active()

    def clear_pause(self, bid: int) -> None:
        with self._guard:
            self._pauses.discard(bid)
            self._resume_override = True

    def close(self) -> None:
        self._stop.set()
        self.wake()
        if self._thread is not None:
            self._thread.join()

    def _requested(self, bid: int) -> bool:
        with self._guard:
            return self._stop.is_set() or bid in self._pauses or self._active()

    def _loop(self) -> None:
        store = Store(self.settings.data_dir, config=config_store(self.settings.config_dir))
        try:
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
        jobs: Mapping[str, JobHandler] = {}
        try:
            with store.batch() as conn:
                conn.execute("UPDATE build SET state='running' WHERE id=?", (bid,))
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
                self._gpu_lease, self._gpu_bid = lease, bid
                lease.configure_wait(
                    timeout=600 if row["kind"] == "hourly" else 1800,
                    stop_requested=lambda: self._requested(bid),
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
                        with store.batch() as conn:
                            options = json.loads(
                                conn.execute("SELECT params FROM build WHERE id=?", (bid,)).fetchone()[0]
                            )
                            selected = options.setdefault("wave_mail_ids", {})
                            key = str(arguments["wave"])
                            if key not in selected:
                                selected[key] = pending_pipeline(
                                    conn, int(options.get("wave_size", WAVE_SIZES[row["kind"]]))
                                )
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
                        if "wave_limit" in json.loads(step["params"]):
                            with store.batch() as conn:
                                options = json.loads(
                                    conn.execute("SELECT params FROM build WHERE id=?", (bid,)).fetchone()[0]
                                )
                                if "wave_total_mails" not in options:
                                    options["wave_total_mails"] = pending_pipeline_count(conn)
                                    conn.execute(
                                        "UPDATE build SET params=? WHERE id=?", (json.dumps(options), bid)
                                    )
                        jid = runner.submit(step["kind"], json.loads(step["params"]))
                        with store.batch() as conn:
                            conn.execute("UPDATE build_step SET job_id=? WHERE id=?", (jid, step["id"]))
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
                if state == JobState.FAILED and step["kind"] == PST_CAPTURE and _locked(store, step):
                    # Outlook이 연 PST는 잠겨 있다. 빌드는 멈추지 않고 그 PST만 건너뛴다(야간에 다시 읽음).
                    with store.batch() as conn:
                        conn.execute(
                            "UPDATE build_step SET result=? WHERE id=?",
                            (json.dumps({"path": "locked"}), step["id"]),
                        )
                    continue
                if state == JobState.FAILED:
                    with store.batch() as conn:
                        conn.execute(
                            "UPDATE build SET state='failed',error=? WHERE id=?",
                            ("단계 실행에 실패했습니다. 연결과 원천을 확인한 뒤 다시 시도하세요.", bid),
                        )
                    return True
            if self._next_wave(store, bid):
                return True
            with store.batch() as conn:
                conn.execute(
                    "UPDATE build SET state='done',finished_at=?,error=NULL WHERE id=?", (now_utc(), bid)
                )
        except Exception:
            logging.getLogger(__name__).exception(
                "", extra={"safe_event": "build_exception", "build_id": bid}
            )
            with store.batch() as conn:
                conn.execute(
                    "UPDATE build SET state='failed',error=? WHERE id=?",
                    ("빌드를 시작하지 못했습니다. 설정과 원천을 확인하세요.", bid),
                )
        finally:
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
                    self.runtime.evaluate_if_changed(store)
                except Exception as exc:
                    # 평가 실패는 수집 완료를 되돌리지 않는다. 다음 야간 실행에서 재시도한다.
                    logging.getLogger(__name__).warning("검색 평가 실행 실패: %s", type(exc).__name__)
            if row["kind"] in RUN_KINDS and final in {"done", "failed"}:
                count = store.writer.execute(
                    "SELECT COALESCE(SUM(j.progress_done),0) FROM job j JOIN build_step s ON s.job_id=j.id"
                    " WHERE s.build_id=?",
                    (bid,),
                ).fetchone()[0]
                log_run(self.settings, row["kind"], final, count)
        return True

    @staticmethod
    def _next_wave(store: Store, bid: int) -> bool:
        """완료한 물결과 다음 단계 목록을 함께 저장한다. 중단해도 같은 물결을 두 번 만들지 않는다."""
        with store.batch() as conn:
            row = conn.execute("SELECT kind,params FROM build WHERE id=?", (bid,)).fetchone()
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
            if pending_pipeline(conn, 1) and options["waves_completed"] < options.get("max_waves", 2**31):
                steps = _wave_steps(
                    options.get("wave_size", WAVE_SIZES[row["kind"]]), options["waves_completed"] + 1
                )
            else:
                options["waves_done"] = True
                steps = (
                    []
                    if row["kind"] == "hourly" or "max_waves" in options
                    else [
                        (name, {})
                        for name in ("interpretation.recent", "ingestion.okf_render", "search.index")
                    ]
                )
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
        self._drain(store)
        return self._requested(bid)

    def _paused(self, store: Store, bid: int, *, reason: str | None = None) -> None:
        with self._guard:
            reason = "user" if bid in self._pauses else "user_active" if self._active() else reason
        # 정상 서버 종료도 재기동 때 자동으로 이어 하도록 running을 유지한다.
        with store.batch() as conn:
            conn.execute(
                "UPDATE build SET state=?,pause_reason=? WHERE id=?",
                ("running" if self._stop.is_set() else "paused", reason, bid),
            )
