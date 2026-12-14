"""최근 스레드 묶음의 파일·카드·상세·메일을 해석한다."""

from __future__ import annotations

import sqlite3
import threading
import time
from collections.abc import Callable, Collection
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field, replace
from datetime import datetime
from functools import cache, partial
from pathlib import Path
from typing import Any, cast

from mailmgr.core.config.models import MAX_LANES
from mailmgr.core.config.start_date import in_range
from mailmgr.core.events import MAIL_INTERPRETED, THREAD_INTERPRETED, publish
from mailmgr.core.file_skip import EMPTY_SKIP, SkipRule
from mailmgr.core.jobs import (
    STOP_GRACE_SECONDS,
    BatchContext,
    BatchResult,
    JobInterrupted,
    NeedsPreparation,
    OutsideWork,
)
from mailmgr.core.llm import LlmGateway, load_stage
from mailmgr.core.store import BlobStore
from mailmgr.features.interpretation.domain.thread_card import rule_card
from mailmgr.features.interpretation.domain.window import (
    InterpretationSchedule,
    InterpretationWindow,
    can_start,
)
from mailmgr.features.interpretation.okf import InterpretationWriter, ThreadCardWriter
from mailmgr.features.interpretation.service import (
    DESCRIPTION_STAGE,
    ELIGIBLE,
    IMAGE_SUMMARY_STAGE,
    MAIL_STAGE,
    VISION_STAGE,
    FilesJob,
    MailInput,
    MailsJob,
    MailState,
    Release,
    _Writes,
    mail_files,
    mail_input,
)
from mailmgr.features.interpretation.thread_cards import (
    DETAIL_STAGE,
    THREAD_STAGE,
    CardMaker,
    Owners,
    ThreadInput,
    is_pending,
    no_owners,
    pending_detail_hash,
    pending_threads,
    thread_input,
)

RECENT = "interpretation.recent"
# 동시 해석은 이 단계가 모두 로컬 Ollama가 아닐 때만 한다(GPU 하나를 나눠 쓰지 않는다).
PARALLEL_STAGES = (
    VISION_STAGE,
    IMAGE_SUMMARY_STAGE,
    DESCRIPTION_STAGE,
    THREAD_STAGE,
    DETAIL_STAGE,
    MAIL_STAGE,
)
LOCAL_ENDPOINT = "ollama"
# 동시 해석 항목: ("file", (종류, 해시)) · ("card"|"detail", 스레드) · ("mail", 메일)
ItemKey = tuple[str, object]


@dataclass(frozen=True)
class ThreadWork:
    # 아직 스레드가 없는 메일은 음수 키로 한 통씩 처리한다(정규화 전·복구 경로).
    key: int
    stamp: str
    mail_ids: tuple[int, ...]
    pending_mails: tuple[int, ...]
    check_card: bool
    blocked: bool = False


@dataclass
class _Closing:
    """작업 끝 정리. 처리할 항목이 없어진 뒤 두 묶음으로 나눠, 전체를 훑는 조회와 파일 일을 밖에서 한다.

    1. 준비(읽기)에서 남은 메일 수와 바꿀 것을 찾고, 쓰기 트랜잭션에서는 카드 폐기·이벤트만 저장한다.
    2. 준비에서 문서를 지우고 다시 쓰고, 쓰기 트랜잭션에서는 작업 완료만 저장한다.

    이벤트를 파일보다 먼저 저장한다. 그 사이 멈춰도 문서가 여전히 빠져 있으므로 다음 정리가 같은 이벤트를 다시
    낸다(구독 처리는 멱등). 파일을 먼저 쓰면 빠진 문서가 보이지 않아 이벤트를 잃을 수 있다.
    """

    planned: bool = False  # 1의 준비를 마쳤다
    saved: bool = False  # 1을 저장했다
    written: bool = False  # 2의 준비(파일)를 마쳤다
    seconds: float = 0.0
    remaining: int = 0
    missing_mails: list[int] = field(default_factory=list)  # 해석 문서를 다시 쓸 메일
    retired: list[int] = field(default_factory=list)  # 등재 구성원이 없어 폐기할 카드
    threads: list[int] = field(default_factory=list)  # 카드 문서가 생기거나 없어질 스레드
    changed: set[int] = field(default_factory=set)  # 2에서 실제로 문서가 생기거나 없어진 스레드


def pending_work(
    conn: sqlite3.Connection,
    state: MailState,
    owners: Collection[str] = (),
    cutoff: str | None = None,
    *,
    skipped: Collection[str] = (),
) -> list[ThreadWork]:
    """해석할 스레드 묶음.

    `cutoff`(가져오기 시작일 경계)가 있으면 기간 밖 메일과 그런 메일뿐인 스레드는 뺀다.
    """
    pending = set(pending_mails(conn, state, skipped=skipped))
    cards = set(pending_threads(conn, state, owners, include_details=True, skipped=skipped))
    if cutoff is not None:
        recent_threads = {
            int(row[0])
            for row in conn.execute(
                "SELECT tm.thread_id FROM thread_member tm JOIN mail m ON m.id=tm.mail_id"
                " GROUP BY tm.thread_id HAVING MAX(COALESCE(m.received_at,m.sent_at,'')) >= ?",
                (cutoff,),
            )
        }
        cards &= recent_threads
    groups: dict[int, list[int]] = {}
    stamps: dict[int, str] = {}
    for row in conn.execute(
        "SELECT m.id,tm.thread_id,COALESCE(m.received_at,m.sent_at,'') AS stamp FROM mail m"
        " LEFT JOIN thread_member tm ON tm.mail_id=m.id WHERE m.is_restored=0"
        " ORDER BY COALESCE(m.received_at,m.sent_at,'') DESC,m.id DESC"
    ):
        mid = int(row["id"])
        if not in_range(row["stamp"] or None, cutoff) or state(conn, mid) not in ELIGIBLE:
            continue
        key = int(row["thread_id"]) if row["thread_id"] is not None else -mid
        groups.setdefault(key, []).append(mid)
        stamps.setdefault(key, row["stamp"])
    # 복원 메일만 있는 스레드도 카드를 만들 수 있다. 표시할 대상 메일 수는 0이다.
    for tid in cards:
        groups.setdefault(tid, [])
        stamps.setdefault(tid, "")
    return sorted(
        [
            ThreadWork(key, stamps[key], tuple(mids), tuple(m for m in mids if m in pending), key > 0)
            for key, mids in groups.items()
            if key in cards or any(m in pending for m in mids)
        ],
        key=lambda work: (work.stamp, abs(work.key)),
        reverse=True,
    )


def pending_mails(
    conn: sqlite3.Connection,
    state: MailState,
    *,
    after: tuple[str, int] | None = None,
    limit: int | None = None,
    skipped: Collection[str] = (),
) -> list[int]:
    """파일 대기도 포함한다. 같은 입력의 성공·실패는 다시 고르지 않는다."""
    result = []
    for row in conn.execute(
        "SELECT m.id,i.input_hash FROM mail m JOIN mail_body b ON b.mail_id=m.id"
        " LEFT JOIN mail_interpretation i ON i.mail_id=m.id WHERE m.is_restored=0"
        " AND (? IS NULL OR COALESCE(m.received_at,m.sent_at,'')<?"
        " OR (COALESCE(m.received_at,m.sent_at,'')=? AND m.id<?))"
        " ORDER BY COALESCE(m.received_at,m.sent_at) DESC,m.id DESC",
        (after[0], after[0], after[0], after[1]) if after else (None, None, None, None),
    ):
        mid = int(row["id"])
        current = state(conn, mid)
        if current not in ELIGIBLE:
            continue
        if _mail_pending(conn, mid, str(current), row["input_hash"], skipped=skipped):
            result.append(mid)
            if limit is not None and len(result) >= limit:
                break
    return result


def _mail_pending(
    conn: sqlite3.Connection,
    mid: int,
    current: str,
    saved_hash: str | None,
    *,
    skipped: Collection[str] = (),
) -> bool:
    value = (
        (mail_input(conn, mid, current, skipped=skipped) if skipped else mail_input(conn, mid, current))
        if saved_hash
        else None
    )
    summary_pending = any(
        conn.execute(
            "SELECT 1 FROM image_text t LEFT JOIN image_summary s USING(blob_hash)"
            " WHERE t.blob_hash=? AND t.status='done' AND s.blob_hash IS NULL",
            (ref.blob_hash,),
        ).fetchone()
        for ref in mail_files(conn, mid, "")
        if ref.blob_hash not in skipped
    )
    return value is None or saved_hash != value.input_hash or summary_pending


class RecentJob:
    kind = RECENT

    def __init__(
        self,
        blobs: BlobStore,
        root: Path,
        mail_state: MailState,
        gateway: LlmGateway | None,
        release: Release | None = None,
        *,
        window: InterpretationWindow | InterpretationSchedule | None = None,
        clock: Callable[[], datetime] = datetime.now,
        timer: Callable[[], float] = time.monotonic,
        acquire: Callable[[], None] | None = None,
        acquire_model: Callable[[str], None] | None = None,
        batch_size: int = 50,
        stop_grace: float = STOP_GRACE_SECONDS,
        owners: Owners = no_owners,
        parallel: Callable[[], int] | None = None,
        cutoff: Callable[[], str | None] = lambda: None,
        skip: SkipRule = EMPTY_SKIP,
    ) -> None:
        # 가져오기 시작일 경계(UTC). 기간 밖 메일은 해석하지 않는다(초기 구축 설계 "가져오기 시작일").
        self.cutoff = cutoff
        self.skip = skip
        self._skipped: frozenset[str] | None = None
        # 파일·메일 해석의 LLM 호출·GPU 자리 대기는 쓰기 트랜잭션 밖에서 한다(OutsideWork).
        self.outside = OutsideWork(stop_grace)
        self.files = FilesJob(
            blobs,
            mail_state,
            gateway,
            release,
            acquire=acquire,
            acquire_model=acquire_model,
            outside=self.outside,
            skip=skip,
        )
        self.mails = MailsJob(
            root,
            mail_state,
            gateway,
            release,
            acquire=acquire,
            acquire_model=acquire_model,
            outside=self.outside,
            skip=skip,
        )
        self.window, self.clock, self.timer = window or InterpretationWindow(), clock, timer
        self._ignore_window = False  # 지금 AI 정리: 이번 잡은 시간대를 열린 것으로 본다
        self._stop_at: str | None = None
        self.cards = CardMaker(gateway, outside=self.outside, acquire=acquire, acquire_model=acquire_model)
        self.owners = owners
        self._pending: list[ThreadWork] | None = None
        self._closing: _Closing | None = None
        self.batch_size = batch_size
        # 동시 해석(첨부 설계 "외부 API 동시 해석"): 항목별 밖 계산 결과, 다음 묶음 전에 할 호출,
        # 이번 작업에서 이미 처리한 항목(실패해도 다시 고르지 않는다).
        self.parallel = parallel or (lambda: 1)
        # 동시 해석(첨부 설계 "외부 API 동시 해석"): 항목별 밖 계산 결과, 칸에서 도는 호출, 다음 준비 때
        # 칸에 넣을 호출, 이번 작업에서 이미 처리한 항목(실패해도 다시 고르지 않는다).
        self._items: dict[ItemKey, OutsideWork] = {}
        self._running: dict[ItemKey, Future[None]] = {}
        self._queue: list[tuple[ItemKey, NeedsPreparation]] = []
        self._tried: tuple[int, set[ItemKey]] = (-1, set())
        self._prepared_seconds = 0.0
        self._pool: ThreadPoolExecutor | None = None
        self._stopped = threading.Event()
        self._unload: list[str] = []  # 이번 묶음에서 다 쓴 모델의 단계. 커밋한 뒤 트랜잭션 밖에서 내린다
        self._unload_writes = _Writes()

    def finish(self) -> None:
        # 일시정지·실패로 끝나도 다 쓴 모델은 내린다. 여기서는 저장할 트랜잭션이 없어 모델 크기 기록은 버린다
        # (다음에 그 모델을 쓸 때 다시 잰다).
        self._release_models()
        self._unload_writes.calls.clear()
        self._pending = self._closing = None
        self._skipped = None
        self.files.finish()
        self.mails.finish()
        self.outside.clear()
        # 일시정지·실패로 끝날 때 칸에서 도는 호출은 멈춤 신호를 받아 유예 시간 안에 버려진다.
        self._stopped.set()
        if self._running:
            wait(list(self._running.values()))
        if self._pool is not None:
            self._pool.shutdown(wait=True)
        self._pool, self._stopped = None, threading.Event()
        self._items, self._running, self._queue, self._tried = {}, {}, [], (-1, set())

    def _skipped_hashes(self, conn: sqlite3.Connection) -> frozenset[str]:
        if self._skipped is None:
            self._skipped = self.skip.skipped_hashes(conn)
        return self._skipped

    def _input(self, conn: sqlite3.Connection, mid: int) -> MailInput | None:
        state = str(self.mails.mail_state(conn, mid))
        skipped = self._skipped_hashes(conn)
        return mail_input(conn, mid, state, skipped=skipped) if skipped else mail_input(conn, mid, state)

    def _open(self, key: object) -> bool:
        # 다시 도는 시도도 처음 시도의 시간대 판단을 쓴다. 밖에서 모델을 부르는 동안 시간대가 끝나도
        # 이미 시작한 항목은 지금처럼 끝까지 한다.
        return self.outside.remember(("window", key), self._window_open)

    def _window_open(self) -> bool:
        return self._ignore_window or can_start(self.window, self.clock(), self._stop_at)

    def _release_later(self, *stages: str) -> None:
        """다 쓴 모델 내리기를 쓰기 잠금 밖으로 미룬다. 로컬 모델 서버가 꺼졌거나 바쁘면 수 초 걸린다."""
        if self.files.loaded:
            self._unload.append(self.files.loaded)
            self.files.loaded = None
        self._unload += stages

    def _release_models(self) -> None:
        stages, self._unload = self._unload, []
        if self.files.release is not None:
            for stage in stages:
                self.files.release(self._unload_writes, stage)  # type: ignore[arg-type]

    def run_batch(self, ctx: BatchContext, cursor: Any | None) -> BatchResult:
        for sql, params in self._unload_writes.calls:
            ctx.conn.execute(sql, params)
        result = self._run_open_batch(ctx, cursor)
        self._unload_writes.calls.clear()  # 밖의 계산이 필요해 되돌린 묶음은 다음 시도에서 다시 쓴다
        return result

    def _run_open_batch(self, ctx: BatchContext, cursor: Any | None) -> BatchResult:
        if self._closing is not None:
            return self._close_batch(ctx, cursor, self._closing)
        self._ignore_window = bool(ctx.params.get("ignore_window"))
        self._stop_at = ctx.params.get("stop_at")
        lanes = self._lanes()
        with self.outside.attempt():
            # 칸에서 도는 호출이 남았으면 동시 처리 수를 줄였거나 시간대가 끝났어도 그 항목은 마저 저장한다.
            if self._running or self._queue or (lanes > 1 and self._window_open()):
                return self._run_parallel(ctx, cursor, lanes)
            return self._run_batch(ctx, cursor)

    def _lanes(self) -> int:
        gateway = self.mails.gateway
        if gateway is None:
            return 1
        lanes = max(1, min(MAX_LANES, int(self.parallel())))
        if lanes > 1 and any(
            load_stage(gateway.config, stage).endpoint == LOCAL_ENDPOINT for stage in PARALLEL_STAGES
        ):
            return 1
        return lanes

    def prepare_batch(self, ctx: BatchContext, cursor: Any | None) -> None:
        """전체를 훑는 조회·끝 정리의 파일 일을 하고, 동시 해석이면 칸의 호출 하나가 끝날 때까지 기다린다.

        동시 해석은 지난 묶음이 모은 모델 호출을 빈 칸에 넣는다. 결과는 항목별 OutsideWork에 남아 다음
        묶음에서 그 항목이 쓴다. 다른 칸은 그동안 계속 돈다.
        """
        self._release_models()
        if self._closing is not None:
            self._prepare_closing(ctx.conn, self._closing)
            return
        if self._pending is None:
            started = self.timer()
            self._pending = self._load_pending(ctx.conn, cursor)
            self._prepared_seconds += self.timer() - started
        queue, self._queue = self._queue, []
        if not queue and not self._running:
            return
        started = self.timer()
        stop = ctx.stop_requested
        try:
            for key, need in queue:
                if need.thread:
                    if self._pool is None:
                        self._pool = ThreadPoolExecutor(max_workers=MAX_LANES, thread_name_prefix="interpret")
                    # 멈춤 확인은 작업 스레드의 DB 연결을 쓰므로 여기서만 부르고 칸에는 신호만 준다.
                    # 칸이 직접 부르면 SQLite가 거부해 모든 항목이 실패로 기록됐다(2026-11-26 e2e).
                    self._running[key] = self._pool.submit(need.work, self._stopped.is_set)
                else:  # GPU 자리 대기·모델 전환 기록은 작업 스레드에서 바로
                    done: Future[None] = Future()
                    need.work(stop)
                    done.set_result(None)
                    self._running[key] = done
            futures = list(self._running.values())
            while not wait(futures, timeout=0.1, return_when=FIRST_COMPLETED).done:
                if stop():
                    self._stopped.set()
                    wait(futures)  # 멈춤 신호를 받은 호출은 유예 시간 안에 끝나거나 버려진다
                    break
            for future in futures:
                if future.done() and isinstance(future.exception(), JobInterrupted):
                    raise cast(JobInterrupted, future.exception())
        finally:
            self._prepared_seconds += self.timer() - started

    def _run_parallel(self, ctx: BatchContext, cursor: Any | None, lanes: int) -> BatchResult:
        """스레드마다 차례(파일 → 카드·카드 상세 → 메일)를 따로 밟으며 칸이 빌 때마다 항목을 채운다.

        끝난 호출의 항목은 받은 결과로 저장하고, 새 항목은 저장점 안에서 처리해 본다. 모델 호출이 필요하면
        저장점으로 되돌리고 그 호출을 다음 준비(prepare_batch) 때 빈 칸에 넣는다.
        """
        started = self.timer()
        previous = cursor or {}
        conn = ctx.conn
        if self._tried[0] != ctx.job_id:
            self._tried = (ctx.job_id, set())
        tried = self._tried[1]
        after = previous.get("after_thread")
        if self._pending is None:
            self._pending = self._load_pending(conn, cursor)
        owners = self.owners(conn)
        counts = {"mails": 0, "files": 0, "cards": 0, "details": 0, "empty_details": 0}
        writer = InterpretationWriter(conn, self.mails.root, self.mails.mail_state)
        deferred = not self._window_open()
        visited: set[ItemKey] = set()

        def attempt(key: ItemKey, process: Callable[[], None]) -> bool:
            """처리해 보고 모델 호출 없이 끝났으면 참."""
            item = self._items.setdefault(key, OutsideWork(self.outside.grace))
            item.restart()
            conn.execute("SAVEPOINT interpret_item")
            self.files.outside = self.mails.outside = self.cards.outside = item
            try:
                process()
            except NeedsPreparation as need:
                conn.execute("ROLLBACK TO interpret_item")
                self._queue.append((key, need))
                return False
            else:
                tried.add(key)
                self._items.pop(key, None)
                return True
            finally:
                conn.execute("RELEASE interpret_item")
                self.files.outside = self.mails.outside = self.cards.outside = self.outside

        # 최근 스레드부터 칸이 찰 때까지 들인다(메일 수로 세지 않는다: 카드 차례는 메일이 많아도 호출 1건).
        # 칸에서 호출이 도는 스레드는 칸이 찼어도 들러 끝난 결과를 저장한다. 모델 호출 없이 끝나는 항목은
        # 쓰기 트랜잭션이 길어지지 않게 한 묶음에 동시 처리 수의 두 배까지만 처리한다.
        quick = 0
        finished: set[int] = set()

        def room() -> bool:
            return not deferred and len(self._running) + len(self._queue) < lanes and quick < 2 * lanes

        for work in self._pending:
            if not room() and not self._running.keys() - visited:
                break
            items = self._thread_items(ctx, work, owners, tried, writer, counts)
            for key, process in items:
                if key in visited:
                    continue
                visited.add(key)
                future = self._running.get(key)
                if future is not None:
                    if not future.done():
                        continue
                    del self._running[key]
                    future.result()  # 멈춤으로 버려진 호출은 prepare_batch가 이미 일시정지시켰다
                    quick += attempt(key, process)
                elif room():
                    # 끝났지만 아직 저장하지 않은 호출도 칸을 차지한다(그 항목이 다음 호출을 낼 수 있다).
                    quick += attempt(key, process)
            if not items:
                finished.add(work.key)
        # 차례가 바뀌어 더는 고르지 않는 항목의 끝난 호출은 버린다(다음에 그 항목을 고르면 다시 부른다).
        for key in [k for k, f in self._running.items() if f.done() and k not in visited]:
            self._running.pop(key).result()
            self._items.pop(key, None)
        self._release_later()
        if finished:
            # 끝난 스레드는 위치와 상관없이 뺀다. 커서는 앞에서부터 이어서 끝난 스레드까지만 옮긴다.
            for work in self._pending:
                if work.key not in finished:
                    break
                after = (work.stamp, work.key)
            self._pending = [w for w in self._pending if w.key not in finished]
        idle = not self._running and not self._queue
        done = idle and (deferred or not self._pending)
        remaining = sum(len(w.mail_ids) for w in self._pending)
        if done:
            self._closing = _Closing()
        elapsed = self.timer() - started + self._prepared_seconds
        self._prepared_seconds = 0.0
        value = {
            "processed_mails": previous.get("processed_mails", 0) + counts["mails"],
            "processed_files": previous.get("processed_files", 0) + counts["files"],
            "processed_cards": previous.get("processed_cards", 0) + counts["cards"],
            "processed_card_details": previous.get("processed_card_details", 0) + counts["details"],
            "empty_card_details": previous.get("empty_card_details", 0) + counts["empty_details"],
            "elapsed_seconds": previous.get("elapsed_seconds", 0.0) + elapsed,
            "remaining_mails": remaining,
            "deferred": deferred,
            "after_thread": after,
        }
        return BatchResult(value, counts["mails"], False, remaining=remaining, closing=done)

    def _thread_items(
        self,
        ctx: BatchContext,
        work: ThreadWork,
        owners: Collection[str],
        tried: set[ItemKey],
        writer: InterpretationWriter,
        counts: dict[str, int],
    ) -> list[tuple[ItemKey, Callable[[], None]]]:
        """스레드 하나의 지금 차례 남은 항목. 앞 차례가 끝나야 다음 차례를 준다. 비면 그 스레드는 끝났다."""
        conn = ctx.conn
        mids = list(work.mail_ids)
        # 복원 구성원은 남은 메일 수에는 세지 않지만 카드에 넣을 파일 설명은 필요하다.
        if work.key > 0:
            mids += [
                int(row[0])
                for row in conn.execute(
                    "SELECT m.id FROM thread_member tm JOIN mail m ON m.id=tm.mail_id"
                    " WHERE tm.thread_id=? AND m.is_restored=1",
                    (work.key,),
                )
                if self.mails.mail_state(conn, int(row[0])) == "indexed"
            ]
        files: list[tuple[ItemKey, Callable[[], None]]] = [
            (("file", (kind, digest)), partial(self._do_file, ctx, kind, digest, counts))
            for kind, digest in self.files.pending(conn, 2**31 - 1, mids)
            if ("file", (kind, digest)) not in tried
        ]
        if files:
            return files
        skipped = self._skipped_hashes(conn)
        if work.key > 0:
            value = (
                thread_input(conn, work.key, self.mails.mail_state, owners, skipped=skipped)
                if skipped
                else thread_input(conn, work.key, self.mails.mail_state, owners)
            )
            if value is not None:
                if is_pending(conn, value):
                    if ("card", work.key) not in tried:
                        return [(("card", work.key), partial(self._do_card, ctx, value, counts))]
                elif (
                    pending_detail_hash(conn, work.key) == value.input_hash
                    and ("detail", work.key) not in tried
                ):
                    return [(("detail", work.key), partial(self._do_detail, ctx, value, counts))]
        mails: list[tuple[ItemKey, Callable[[], None]]] = []
        for mid in work.mail_ids:
            saved = conn.execute(
                "SELECT input_hash FROM mail_interpretation WHERE mail_id=?", (mid,)
            ).fetchone()
            state = str(self.mails.mail_state(conn, mid))
            if ("mail", mid) in tried or not _mail_pending(
                conn, mid, state, saved[0] if saved else None, skipped=skipped
            ):
                continue
            mails.append((("mail", mid), partial(self._do_mail, ctx, mid, writer, counts)))
        return mails

    def _do_file(self, ctx: BatchContext, kind: str, digest: str, counts: dict[str, int]) -> None:
        self.files.process_item(ctx, kind, digest)
        counts["files"] += 1

    def _do_card(self, ctx: BatchContext, value: ThreadInput, counts: dict[str, int]) -> None:
        self.cards.process_item(ctx, value)
        ThreadCardWriter(ctx.conn, self.mails.root, self.mails.mail_state).render(value.thread_id)
        counts["cards"] += 1

    def _do_detail(self, ctx: BatchContext, value: ThreadInput, counts: dict[str, int]) -> None:
        length = self.cards.process_detail(ctx, value)
        if length is not None:
            counts["details"] += 1
            counts["empty_details"] += length == 0

    def _do_mail(
        self, ctx: BatchContext, mid: int, writer: InterpretationWriter, counts: dict[str, int]
    ) -> None:
        value = self._input(ctx.conn, mid)
        if value is None:
            return
        method, _ = value.rule()
        if self.mails.gateway is None and (method == "llm" or value.files):
            return
        self.mails.process_item(ctx, value)
        writer.render(mid)
        publish(ctx.conn, MAIL_INTERPRETED, {"mail_id": mid})
        counts["mails"] += 1

    def _run_batch(self, ctx: BatchContext, cursor: Any | None) -> BatchResult:
        started = self.timer()
        previous = cursor or {}
        processed = file_count = card_count = detail_count = empty_detail_count = 0
        deferred = not self._open("start")
        after = previous.get("after_thread")  # 옛 메일 커서는 스레드 순서에 쓸 수 없다.
        if self._pending is None:
            self._pending = self._load_pending(ctx.conn, cursor)
        pending = self._pending
        selected: list[ThreadWork] = []
        size = 0
        for work in pending:
            if selected and size >= self.batch_size:
                break
            selected.append(work)
            size += len(work.mail_ids)
        next_work = list(selected)
        writer = InterpretationWriter(ctx.conn, self.mails.root, self.mails.mail_state)
        attempted_mail = attempted_card = attempted_detail = preparing = False
        completed: set[int] = set()

        @cache
        def card_input(tid: int) -> ThreadInput | None:
            skipped = self._skipped_hashes(ctx.conn)
            compute = (
                partial(
                    thread_input, ctx.conn, tid, self.mails.mail_state, self.owners(ctx.conn), skipped=skipped
                )
                if skipped
                else partial(thread_input, ctx.conn, tid, self.mails.mail_state, self.owners(ctx.conn))
            )
            return self.outside.remember(("card_input", tid), compute)

        def result(*, partial: bool = False) -> BatchResult:
            nonlocal processed, after
            if not partial and not deferred:
                completed.update(w.key for w in selected)
            processed = sum(len(w.mail_ids) for w in next_work if w.key in completed and not w.blocked)
            for work in selected:
                if work.key not in completed:
                    break
                after = (work.stamp, work.key)
            self._pending = [w for w in next_work if w.key not in completed] + pending[len(selected) :]
            done = deferred or (not partial and not self._pending)
            remaining = sum(len(w.mail_ids) for w in self._pending)
            if done:
                self._closing = _Closing()
            value = {
                "processed_mails": previous.get("processed_mails", 0) + processed,
                "processed_files": previous.get("processed_files", 0) + file_count,
                "processed_cards": previous.get("processed_cards", 0) + card_count,
                "processed_card_details": previous.get("processed_card_details", 0) + detail_count,
                "empty_card_details": previous.get("empty_card_details", 0) + empty_detail_count,
                "elapsed_seconds": previous.get("elapsed_seconds", 0.0)
                + self.timer()
                - started
                + self._prepared_seconds
                + self.outside.seconds,
                "remaining_mails": remaining,
                "deferred": deferred,
                "after_thread": after,
            }
            self._prepared_seconds = 0.0
            return BatchResult(value, processed, False, remaining=remaining, closing=done)

        try:
            if not deferred:
                mids = [mid for work in selected for mid in work.mail_ids]
                # 복원 구성원은 남은 메일 수에는 세지 않지만 카드에 넣을 파일 설명은 필요하다.
                mids += [
                    int(row[0])
                    for work in selected
                    if work.key > 0
                    for row in ctx.conn.execute(
                        "SELECT m.id FROM thread_member tm JOIN mail m ON m.id=tm.mail_id"
                        " WHERE tm.thread_id=? AND m.is_restored=1",
                        (work.key,),
                    )
                    if self.mails.mail_state(ctx.conn, int(row[0])) == "indexed"
                ]
                while items := self.files.pending(ctx.conn, 2**31 - 1, mids):
                    for kind, blob_hash in items:
                        if not self._open(("file", kind, blob_hash)):
                            deferred = True
                            break
                        self.files.process_item(ctx, kind, blob_hash)
                        file_count += 1
                        if self.batch_size == 1:
                            return result(partial=True)
                    if deferred:
                        break
                self._release_later()  # 실제 작업(batch_size=1)에서는 파일 묶음이 끝날 때 이미 내렸다
                if not deferred:
                    for index, work in enumerate(selected):
                        if not work.check_card or work.key < 0:
                            continue
                        card_value = card_input(work.key)
                        if card_value is None or not is_pending(ctx.conn, card_value):
                            next_work[index] = replace(next_work[index], check_card=False)
                            continue
                        if self.cards.gateway is None and rule_card(card_value.members) is None:
                            next_work[index] = replace(next_work[index], check_card=False, blocked=True)
                            continue
                        if not self._open(("card", work.key)):
                            deferred = True
                            break
                        attempted_card = True
                        self.cards.process_item(ctx, card_value)
                        ThreadCardWriter(ctx.conn, self.mails.root, self.mails.mail_state).render(work.key)
                        card_count += 1
                        next_work[index] = replace(next_work[index], check_card=False)
                        if self.batch_size == 1:
                            if (
                                not work.pending_mails
                                and pending_detail_hash(ctx.conn, work.key) != card_value.input_hash
                            ):
                                completed.add(work.key)
                            return result(partial=True)
                if not deferred:
                    for index, work in enumerate(next_work):
                        if work.key < 0 or work.blocked:
                            continue
                        input_hash = pending_detail_hash(ctx.conn, work.key)
                        if input_hash is None:
                            continue
                        card_value = card_input(work.key)
                        # 새 카드가 실패해 남은 옛 카드에는 지금 입력으로 상세를 만들지 않는다.
                        if card_value is None or card_value.input_hash != input_hash:
                            continue
                        if self.cards.gateway is None:
                            next_work[index] = replace(work, blocked=True)
                            continue
                        if not self._open(("card_detail", work.key)):
                            deferred = True
                            break
                        attempted_detail = True
                        detail_length = self.cards.process_detail(ctx, card_value)
                        if detail_length is not None:
                            detail_count += 1
                            empty_detail_count += detail_length == 0
                        if self.batch_size == 1:
                            if not work.pending_mails:
                                completed.add(work.key)
                            return result(partial=True)
                if not deferred:
                    for index, work in enumerate(next_work):
                        for position, mid in enumerate(work.pending_mails):
                            value = self.outside.remember(("input", mid), partial(self._input, ctx.conn, mid))
                            if value is None:
                                next_work[index] = replace(next_work[index], blocked=True)
                                continue
                            method, _ = value.rule()
                            if self.mails.gateway is None and (method == "llm" or value.files):
                                next_work[index] = replace(next_work[index], blocked=True)
                                continue
                            if not self._open(("mail", mid)):
                                deferred = True
                                break
                            attempted_mail = True
                            self.mails.process_item(ctx, value)
                            writer.render(mid)
                            publish(ctx.conn, MAIL_INTERPRETED, {"mail_id": mid})
                            next_work[index] = replace(
                                next_work[index], pending_mails=work.pending_mails[position + 1 :]
                            )
                            if self.batch_size == 1:
                                if position + 1 == len(work.pending_mails):
                                    completed.add(work.key)
                                return result(partial=True)
                        if deferred:
                            break
                        completed.add(work.key)
        except NeedsPreparation:
            preparing = True
            raise
        finally:
            if not preparing:
                self._release_later()
                if self.mails.gateway:
                    if attempted_mail:
                        self._release_later(MAIL_STAGE)
                    if attempted_detail:
                        self._release_later(DETAIL_STAGE)
                    if attempted_card:
                        self._release_later(THREAD_STAGE)
        return result()

    def _load_pending(self, conn: sqlite3.Connection, cursor: Any | None) -> list[ThreadWork]:
        """저장한 위치 뒤의 해석 대상. 모든 메일·스레드의 입력을 조립하므로 작업마다 한 번만 부른다."""
        after = (cursor or {}).get("after_thread")  # 옛 메일 커서는 스레드 순서에 쓸 수 없다.
        skipped = self._skipped_hashes(conn)
        return [
            w
            for w in pending_work(
                conn, self.mails.mail_state, self.owners(conn), self.cutoff(), skipped=skipped
            )
            if after is None or (w.stamp, abs(w.key)) < (after[0], abs(after[1]))
        ]

    def _prepare_closing(self, conn: sqlite3.Connection, closing: _Closing) -> None:
        started = self.timer()
        if not closing.saved:
            self._plan_closing(conn, closing)
        else:
            self._write_closing(conn, closing)
        closing.seconds += self.timer() - started

    def _plan_closing(self, conn: sqlite3.Connection, closing: _Closing) -> None:
        state = self.mails.mail_state
        closing.remaining = sum(
            len(w.mail_ids)
            for w in pending_work(
                conn, state, self.owners(conn), self.cutoff(), skipped=self._skipped_hashes(conn)
            )
        )
        writer = InterpretationWriter(conn, self.mails.root, state)
        closing.missing_mails = [
            int(row[0])
            for row in conn.execute("SELECT mail_id FROM mail_interpretation")
            if state(conn, int(row[0])) in ELIGIBLE and not writer.exists(int(row[0]))
        ]
        # 구성원이 모두 등재 대상에서 빠진 카드는 모델 호출 없이 폐기한다(조정 기간 형식 판 2는 보호).
        closing.retired = [
            int(row[0])
            for row in conn.execute("SELECT thread_id FROM thread_card WHERE format<2")
            if not self._has_indexed_member(conn, int(row[0]))
        ]
        cards = ThreadCardWriter(conn, self.mails.root, state)
        closing.threads = cards.stale_documents() + [
            int(row[0])
            for row in conn.execute("SELECT thread_id FROM thread_card WHERE status='done' AND format<2")
            if cards.missing(int(row[0]))
        ]
        closing.planned = True

    def _write_closing(self, conn: sqlite3.Connection, closing: _Closing) -> None:
        writer = InterpretationWriter(conn, self.mails.root, self.mails.mail_state)
        writer.prune()
        for mid in closing.missing_mails:
            writer.render(mid)
        cards = ThreadCardWriter(conn, self.mails.root, self.mails.mail_state)
        closing.changed = set(cards.prune())
        for row in conn.execute("SELECT thread_id FROM thread_card WHERE status='done' AND format<2"):
            tid = int(row[0])
            if cards.missing(tid):
                closing.changed.add(tid)
            cards.render(tid)
        writer.indexes()
        closing.written = True

    def _close_batch(self, ctx: BatchContext, cursor: Any | None, closing: _Closing) -> BatchResult:
        conn = ctx.conn
        if not (closing.written if closing.saved else closing.planned):
            self._prepare_closing(conn, closing)
        value = dict(cursor or {})
        value["remaining_mails"] = closing.remaining
        value["elapsed_seconds"] = value.get("elapsed_seconds", 0.0) + closing.seconds
        closing.seconds = 0.0
        if closing.saved:
            # 이벤트를 저장한 뒤 판정이 바뀌어 더 생기거나 없어진 카드 문서가 있으면 마저 알린다.
            for tid in sorted(closing.changed - set(closing.threads)):
                publish(conn, THREAD_INTERPRETED, {"thread_id": tid})
            return BatchResult(value, 0, True, remaining=closing.remaining)
        for mid in closing.missing_mails:
            publish(conn, MAIL_INTERPRETED, {"mail_id": mid})
        for tid in closing.retired:
            # 찾은 뒤 화면에서 판정을 되돌렸을 수 있어 지우기 직전에 다시 본다.
            if not self._has_indexed_member(conn, tid):
                conn.execute("DELETE FROM thread_card WHERE thread_id=?", (tid,))
                publish(conn, THREAD_INTERPRETED, {"thread_id": tid})
        for tid in closing.threads:
            publish(conn, THREAD_INTERPRETED, {"thread_id": tid})
        closing.saved = True
        return BatchResult(value, 0, False, remaining=closing.remaining, closing=True)

    def _has_indexed_member(self, conn: sqlite3.Connection, thread_id: int) -> bool:
        return any(
            self.mails.mail_state(conn, int(m[0])) == "indexed"
            for m in conn.execute("SELECT mail_id FROM thread_member WHERE thread_id=?", (thread_id,))
        )
