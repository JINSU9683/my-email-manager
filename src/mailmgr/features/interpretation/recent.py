"""최근 메일 50통마다 파일 → 메일을 해석하고 시간대 경계에서 정상 종료한다."""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Any

from mailmgr.core.events import MAIL_INTERPRETED, publish
from mailmgr.core.jobs import STOP_GRACE_SECONDS, BatchContext, BatchResult, NeedsPreparation, OutsideWork
from mailmgr.core.llm import LlmGateway
from mailmgr.core.store import BlobStore
from mailmgr.features.interpretation.domain.rules import summary_rule
from mailmgr.features.interpretation.domain.window import InterpretationWindow
from mailmgr.features.interpretation.okf import InterpretationWriter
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

RECENT = "interpretation.recent"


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
        self._pending: list[int] | None = None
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
        processed, file_count = 0, 0
        deferred = not self._open("start")
        after = previous.get("after")
        if self._pending is None:
            self._pending = pending_mails(ctx.conn, self.mails.mail_state, after=after)
        pending = self._pending
        baseline = previous.get("remaining_mails", len(pending))
        writer = InterpretationWriter(ctx.conn, self.mails.root, self.mails.mail_state)
        attempted_mail = preparing = False
        try:
            if not deferred:
                mids = pending[: self.batch_size]
                # 이미지가 끝나야 이미지 첨부 설명도 고를 수 있다. 같은 모델의 일을 모은다.
                while items := self.files.pending(ctx.conn, 2**31 - 1, mids):
                    for kind, blob_hash in items:
                        if not self._open(("file", kind, blob_hash)):
                            deferred = True
                            break
                        self.files.process_item(ctx, kind, blob_hash)
                        file_count += 1
                        if self.batch_size == 1:
                            # 한 메일의 여러 파일도 각각 커밋해 중지·GPU 양보 경계를 만든다.
                            return BatchResult(
                                {
                                    **previous,
                                    "processed_files": previous.get("processed_files", 0) + 1,
                                    "elapsed_seconds": previous.get("elapsed_seconds", 0.0)
                                    + self.timer()
                                    - started
                                    + self.outside.seconds,
                                },
                                0,
                                False,
                                remaining=baseline,
                            )
                    if deferred:
                        break
                self.files._switch(ctx.conn, None)
                if not deferred:
                    for mid in mids:
                        # 밖에서 모델을 부른 뒤 다시 도는 시도는 앞 메일의 입력을 다시 조립하지 않는다.
                        value = self.outside.remember(
                            ("input", mid),
                            partial(self._input, ctx.conn, mid),
                        )
                        if value is None:
                            continue
                        method, _ = summary_rule(value.body, value.state)
                        if self.mails.gateway is None and (method == "llm" or value.files):
                            continue
                        if not self._open(("mail", mid)):
                            deferred = True
                            break
                        attempted_mail = True
                        self.mails.process_item(ctx, value)
                        writer.render(mid)
                        publish(ctx.conn, MAIL_INTERPRETED, {"mail_id": mid})
                        processed += 1
        except NeedsPreparation:
            # 밖에서 모델을 부른 뒤 같은 묶음을 다시 돈다. 그 사이 모델을 내리지 않는다.
            preparing = True
            raise
        finally:
            if not preparing:
                self.files._switch(ctx.conn, None)
                if self.mails.release and self.mails.gateway and attempted_mail:
                    self.mails.release(ctx.conn, MAIL_STAGE)
        done = deferred or len(pending) < self.batch_size
        # 입력 지문은 SQL COUNT로 비교할 수 없다. 이미 고른 최근순 실행 목록의 길이를
        # 재사용한다. 멈췄다 재개하면 커서 뒤를 새로 골라 바뀐 메일도 반영한다.
        self._pending = pending[self.batch_size :]
        # 각 묶음마다 앞선 메일을 다시 비교하지 않는다. 종료 때 실제 잔여량을 한 번 확인한다.
        remaining = len(pending_mails(ctx.conn, self.mails.mail_state)) if done else baseline - processed
        if pending:
            last = ctx.conn.execute(
                "SELECT COALESCE(received_at,sent_at,'') FROM mail WHERE id=?",
                (pending[: self.batch_size][-1],),
            ).fetchone()
            after = (last[0], pending[: self.batch_size][-1])
        if done:
            writer.prune()
            # 출력 뒤 DB 커밋 전 중단되었거나 문서가 지워져도 모델 재실행 없이 복구한다.
            for row in ctx.conn.execute("SELECT mail_id FROM mail_interpretation"):
                mid = int(row[0])
                if self.mails.mail_state(ctx.conn, mid) in ELIGIBLE and not writer.exists(mid):
                    writer.render(mid)
                    publish(ctx.conn, MAIL_INTERPRETED, {"mail_id": mid})
            writer.indexes()
        result = {
            "processed_mails": previous.get("processed_mails", 0) + processed,
            "processed_files": previous.get("processed_files", 0) + file_count,
            # 트랜잭션 밖에서 모델을 부른 시간도 함께 센다.
            "elapsed_seconds": previous.get("elapsed_seconds", 0.0)
            + self.timer()
            - started
            + self.outside.seconds,
            "remaining_mails": remaining,
            "deferred": deferred,
            "after": after,
        }
        return BatchResult(result, processed, done, remaining=0 if done else len(self._pending))
