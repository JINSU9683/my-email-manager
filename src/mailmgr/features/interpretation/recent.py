"""최근 스레드 묶음의 파일·카드·상세·메일을 해석한다."""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable, Collection
from dataclasses import dataclass, replace
from datetime import datetime
from functools import cache, partial
from pathlib import Path
from typing import Any

from mailmgr.core.events import MAIL_INTERPRETED, THREAD_INTERPRETED, publish
from mailmgr.core.jobs import STOP_GRACE_SECONDS, BatchContext, BatchResult, NeedsPreparation, OutsideWork
from mailmgr.core.llm import LlmGateway
from mailmgr.core.store import BlobStore
from mailmgr.features.interpretation.domain.rules import summary_rule
from mailmgr.features.interpretation.domain.thread_card import rule_card
from mailmgr.features.interpretation.domain.window import InterpretationWindow
from mailmgr.features.interpretation.okf import InterpretationWriter, ThreadCardWriter
from mailmgr.features.interpretation.service import (
    ELIGIBLE,
    MAIL_STAGE,
    FilesJob,
    MailInput,
    MailsJob,
    MailState,
    Release,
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


@dataclass(frozen=True)
class ThreadWork:
    # 아직 스레드가 없는 메일은 음수 키로 한 통씩 처리한다(정규화 전·복구 경로).
    key: int
    stamp: str
    mail_ids: tuple[int, ...]
    pending_mails: tuple[int, ...]
    check_card: bool
    blocked: bool = False


def pending_work(
    conn: sqlite3.Connection, state: MailState, owners: Collection[str] = ()
) -> list[ThreadWork]:
    pending = set(pending_mails(conn, state))
    cards = set(pending_threads(conn, state, owners, include_details=True))
    groups: dict[int, list[int]] = {}
    stamps: dict[int, str] = {}
    for row in conn.execute(
        "SELECT m.id,tm.thread_id,COALESCE(m.received_at,m.sent_at,'') AS stamp FROM mail m"
        " LEFT JOIN thread_member tm ON tm.mail_id=m.id WHERE m.is_restored=0"
        " ORDER BY COALESCE(m.received_at,m.sent_at,'') DESC,m.id DESC"
    ):
        mid = int(row["id"])
        if state(conn, mid) not in ELIGIBLE:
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
        value = mail_input(conn, mid, str(current)) if row["input_hash"] else None
        summary_pending = any(
            conn.execute(
                "SELECT 1 FROM image_text t LEFT JOIN image_summary s USING(blob_hash)"
                " WHERE t.blob_hash=? AND t.status='done' AND s.blob_hash IS NULL",
                (ref.blob_hash,),
            ).fetchone()
            for ref in mail_files(conn, mid, "")
        )
        if value is None or row["input_hash"] != value.input_hash or summary_pending:
            result.append(mid)
            if limit is not None and len(result) >= limit:
                break
    return result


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
        window: InterpretationWindow | None = None,
        clock: Callable[[], datetime] = datetime.now,
        timer: Callable[[], float] = time.monotonic,
        acquire: Callable[[], None] | None = None,
        acquire_model: Callable[[str], None] | None = None,
        batch_size: int = 50,
        stop_grace: float = STOP_GRACE_SECONDS,
        owners: Owners = no_owners,
    ) -> None:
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
        )
        self.mails = MailsJob(
            root,
            mail_state,
            gateway,
            release,
            acquire=acquire,
            acquire_model=acquire_model,
            outside=self.outside,
        )
        self.window, self.clock, self.timer = window or InterpretationWindow(), clock, timer
        self.cards = CardMaker(gateway, outside=self.outside, acquire=acquire, acquire_model=acquire_model)
        self.owners = owners
        self._pending: list[ThreadWork] | None = None
        self.batch_size = batch_size

    def finish(self) -> None:
        self._pending = None
        self.outside.clear()

    def _input(self, conn: sqlite3.Connection, mid: int) -> MailInput | None:
        return mail_input(conn, mid, str(self.mails.mail_state(conn, mid)))

    def _open(self, key: object) -> bool:
        # 다시 도는 시도도 처음 시도의 시간대 판단을 쓴다. 밖에서 모델을 부르는 동안 시간대가 끝나도
        # 이미 시작한 항목은 지금처럼 끝까지 한다.
        return self.outside.remember(("window", key), lambda: self.window.contains(self.clock()))

    def run_batch(self, ctx: BatchContext, cursor: Any | None) -> BatchResult:
        with self.outside.attempt():
            return self._run_batch(ctx, cursor)

    def _run_batch(self, ctx: BatchContext, cursor: Any | None) -> BatchResult:
        started = self.timer()
        previous = cursor or {}
        processed = file_count = card_count = detail_count = empty_detail_count = 0
        deferred = not self._open("start")
        after = previous.get("after_thread")  # 옛 메일 커서는 스레드 순서에 쓸 수 없다.
        if self._pending is None:
            all_work = pending_work(ctx.conn, self.mails.mail_state, self.owners(ctx.conn))
            self._pending = [
                w for w in all_work if after is None or (w.stamp, abs(w.key)) < (after[0], abs(after[1]))
            ]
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
            return self.outside.remember(
                ("card_input", tid),
                partial(thread_input, ctx.conn, tid, self.mails.mail_state, self.owners(ctx.conn)),
            )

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
                remaining = sum(
                    len(w.mail_ids)
                    for w in pending_work(ctx.conn, self.mails.mail_state, self.owners(ctx.conn))
                )
                self._maintenance(ctx, writer)
            value = {
                "processed_mails": previous.get("processed_mails", 0) + processed,
                "processed_files": previous.get("processed_files", 0) + file_count,
                "processed_cards": previous.get("processed_cards", 0) + card_count,
                "processed_card_details": previous.get("processed_card_details", 0) + detail_count,
                "empty_card_details": previous.get("empty_card_details", 0) + empty_detail_count,
                "elapsed_seconds": previous.get("elapsed_seconds", 0.0)
                + self.timer()
                - started
                + self.outside.seconds,
                "remaining_mails": remaining,
                "deferred": deferred,
                "after_thread": after,
            }
            return BatchResult(value, processed, done, remaining=remaining)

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
                self.files._switch(ctx.conn, None)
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
                            method, _ = summary_rule(value.body, value.state)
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
                self.files._switch(ctx.conn, None)
                if self.mails.release and self.mails.gateway:
                    if attempted_mail:
                        self.mails.release(ctx.conn, MAIL_STAGE)
                    if attempted_detail:
                        self.mails.release(ctx.conn, DETAIL_STAGE)
                    if attempted_card:
                        self.mails.release(ctx.conn, THREAD_STAGE)
        return result()

    def _maintenance(self, ctx: BatchContext, writer: InterpretationWriter) -> None:
        writer.prune()
        for row in ctx.conn.execute("SELECT mail_id FROM mail_interpretation"):
            mid = int(row[0])
            if self.mails.mail_state(ctx.conn, mid) in ELIGIBLE and not writer.exists(mid):
                writer.render(mid)
                publish(ctx.conn, MAIL_INTERPRETED, {"mail_id": mid})
        # 구성원이 모두 등재 대상에서 빠진 카드는 모델 호출 없이 폐기한다.
        for row in ctx.conn.execute("SELECT thread_id FROM thread_card").fetchall():
            tid = int(row[0])
            if not any(
                self.mails.mail_state(ctx.conn, int(m[0])) == "indexed"
                for m in ctx.conn.execute("SELECT mail_id FROM thread_member WHERE thread_id=?", (tid,))
            ):
                ctx.conn.execute("DELETE FROM thread_card WHERE thread_id=?", (tid,))
                publish(ctx.conn, THREAD_INTERPRETED, {"thread_id": tid})
        cards = ThreadCardWriter(ctx.conn, self.mails.root, self.mails.mail_state)
        for tid in cards.prune():
            publish(ctx.conn, THREAD_INTERPRETED, {"thread_id": tid})
        for row in ctx.conn.execute("SELECT thread_id FROM thread_card WHERE status='done'"):
            tid = int(row[0])
            missing = not cards.exists(tid)
            cards.render(tid)
            if missing and cards.exists(tid):
                publish(ctx.conn, THREAD_INTERPRETED, {"thread_id": tid})
        writer.indexes()
