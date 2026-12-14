"""스레드 입력과 근거 검증 카드의 저장. 다른 기능의 표는 읽기만 한다."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Any

from langchain_core.messages import BaseMessage, HumanMessage

from mailmgr.core.events import THREAD_INTERPRETED, publish
from mailmgr.core.file_skip import EMPTY_SKIP, SkipRule
from mailmgr.core.jobs import BatchContext, BatchResult, NeedsPreparation, OutsideWork
from mailmgr.core.llm import LlmGateway, LlmResult, LlmUnavailable, load_stage
from mailmgr.core.llm.runs import record_run_counts
from mailmgr.core.store import now_utc
from mailmgr.features.interpretation.domain.thread_card import (
    DETAIL_REMINDER,
    FORMAT,
    REMINDER,
    Card,
    Line,
    Member,
    assemble,
    build_card,
    check_reply,
    detail_reply,
    fingerprint,
    keep_lines,
    rule_card,
    wrap,
)
from mailmgr.features.interpretation.service import (
    MailState,
    Release,
    _OutsideCalls,
    archive_member_files,
    mail_files,
)

THREAD_STAGE = "thread_card"
DETAIL_STAGE = "thread_card_detail"
CARDS = "interpretation.thread_cards"
Owners = Callable[[sqlite3.Connection], Collection[str]]


def no_owners(conn: sqlite3.Connection) -> Collection[str]:
    return ()


@dataclass(frozen=True)
class ThreadInput:
    thread_id: int
    title: str
    people: tuple[str, ...]
    members: tuple[Member, ...]
    input_hash: str
    parts: tuple[tuple[int, str, tuple[Mapping[str, Any], ...]], ...] = ()


def body_hash(source: str) -> str:
    return hashlib.sha256(source.encode("utf-8")).hexdigest()


def _members_exist(conn: sqlite3.Connection, value: ThreadInput) -> bool:
    current = {
        int(row[0])
        for row in conn.execute(
            "SELECT tm.mail_id FROM thread_member tm JOIN mail m ON m.id=tm.mail_id WHERE tm.thread_id=?",
            (value.thread_id,),
        )
    }
    return all(member.mail_id in current for member in value.members)


def _person(name: str | None, address: str | None) -> str:
    return f"{name} <{address}>" if name and address else name or address or ""


def _when(iso: str) -> str:
    when = datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone()
    return f"{when:%Y-%m-%d}({'월화수목금토일'[when.weekday()]}) {when:%H:%M}"


def thread_input(
    conn: sqlite3.Connection,
    thread_id: int,
    state: MailState,
    owners: Collection[str],
    *,
    skipped: Collection[str] = (),
) -> ThreadInput | None:
    thread = conn.execute("SELECT title FROM thread WHERE id=?", (thread_id,)).fetchone()
    if thread is None:
        return None
    rows = [
        row
        for row in conn.execute(
            "SELECT m.*,tm.parent_mail_id FROM thread_member tm JOIN mail m ON m.id=tm.mail_id"
            " WHERE tm.thread_id=? ORDER BY COALESCE(m.sent_at,m.received_at,m.created_at),m.id",
            (thread_id,),
        )
        if state(conn, int(row["id"])) == "indexed"
    ]
    if not rows:
        return None
    numbers = {int(row["id"]): n for n, row in enumerate(rows, 1)}
    addresses = {address.casefold() for address in owners}
    members: list[Member] = []
    people: dict[str, None] = {}
    hashes: list[tuple[int, str, list[dict[str, Any]]]] = []
    for row in rows:
        mid = int(row["id"])
        stored = conn.execute(
            "SELECT new_body_md,signature_md FROM mail_body WHERE mail_id=?", (mid,)
        ).fetchone()
        if stored is None:
            return None
        source = stored["new_body_md"]
        text, signature = source.strip(), stored["signature_md"].strip()
        if signature and text.endswith(signature):
            text = text[: -len(signature)].rstrip()
        files: list[tuple[str, str]] = []
        readings: list[dict[str, Any]] = []
        for ref in mail_files(conn, mid, text):
            if ref.kind == "image" and f"img:{ref.blob_hash}" not in text:
                continue
            is_skipped = ref.blob_hash in skipped
            if ref.kind == "image":
                image = conn.execute(
                    "SELECT status FROM image WHERE blob_hash=?", (ref.blob_hash,)
                ).fetchone()
                if image is None:
                    if is_skipped:
                        continue
                    return None
                got = conn.execute(
                    "SELECT t.status,t.description,s.status AS summary_status,s.summary"
                    " FROM image_text t LEFT JOIN image_summary s USING(blob_hash) WHERE t.blob_hash=?",
                    (ref.blob_hash,),
                ).fetchone()
                if got is None and image[0] != "unsupported":
                    if is_skipped:
                        continue
                    return None
                description = (
                    (got["summary"] if got["summary_status"] == "done" else got["description"]) if got else ""
                )
            else:
                got = conn.execute(
                    "SELECT status,description FROM attachment_interpretation WHERE blob_hash=?",
                    (ref.blob_hash,),
                ).fetchone()
                if got is None:
                    if is_skipped:
                        continue
                    return None
                description = got["description"]
            status = got["status"] if got else "failed"
            description = description if status == "done" else "(해석 실패)"
            name = ref.filename or "(이름 없음)"
            readings.append(
                {
                    "hash": ref.blob_hash,
                    "kind": ref.kind,
                    "name": name,
                    "status": status,
                    "description": description,
                }
            )
            if is_skipped:
                continue
            version = conn.execute(
                "SELECT v.ordinal,(SELECT COUNT(*) FROM doc_version WHERE family_id=v.family_id) AS total"
                " FROM doc_version v WHERE v.blob_hash=?",
                (ref.blob_hash,),
            ).fetchone()
            if version:
                name += f" (판 {version['ordinal']}/{version['total']})"
            files.append((name, description))
        # 압축 안 파일 결과는 카드 입력 글에는 넣되 지문(readings)에는 넣지 않는다(설계 2절).
        for mref in archive_member_files(conn, mid):
            if mref.blob_hash in skipped:
                continue
            if mref.kind == "image":
                mgot = conn.execute(
                    "SELECT t.status,t.description,s.status AS summary_status,s.summary"
                    " FROM image_text t LEFT JOIN image_summary s USING(blob_hash) WHERE t.blob_hash=?",
                    (mref.blob_hash,),
                ).fetchone()
                if mgot is None:
                    continue
                mdesc = mgot["summary"] if mgot["summary_status"] == "done" else mgot["description"]
                mstatus = mgot["status"]
            else:
                mgot = conn.execute(
                    "SELECT status,description FROM attachment_interpretation WHERE blob_hash=?",
                    (mref.blob_hash,),
                ).fetchone()
                if mgot is None:
                    continue
                mdesc = mgot["description"]
                mstatus = mgot["status"]
            files.append((mref.filename or "(이름 없음)", mdesc if mstatus == "done" else "(해석 실패)"))
        sender = _person(row["sender_name"], row["sender_address"])
        recipients = tuple(
            _person(r["name"], r["address"])
            for r in conn.execute(
                "SELECT name,address FROM recipient WHERE mail_id=? ORDER BY seq,id", (mid,)
            )
        )
        for person in (sender, *recipients):
            if person:
                people[person] = None
        raw_at = str(row["sent_at"] or row["received_at"] or row["created_at"])
        file_digest = hashlib.sha256(
            json.dumps(readings, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        members.append(
            Member(
                numbers[mid],
                mid,
                _when(raw_at),
                sender,
                recipients,
                (row["sender_address"] or "").casefold() in addresses,
                numbers.get(row["parent_mail_id"]),
                bool(row["is_restored"]),
                re.sub(r"!\[[^\]]*\]\(img:[a-f0-9]{64}\)", "", text).strip(),
                source,
                tuple(files),
                raw_at,
                file_digest,
            )
        )
        hashes.append((mid, source, readings))
    parts = tuple((mid, src, tuple(rds)) for mid, src, rds in hashes)
    return ThreadInput(
        thread_id,
        thread["title"] or "(제목 없음)",
        tuple(people),
        tuple(members),
        fingerprint(hashes),
        parts,
    )


def mark_cards_pending(conn: sqlite3.Connection, mail_ids: Iterable[int]) -> None:
    """카드 입력 해시에 들어가지 않는 이름·제목이 보정됐으면 다시 계산하게 한다."""
    conn.executemany(
        "UPDATE thread_card SET input_hash='',failed_hash=NULL WHERE thread_id="
        "(SELECT thread_id FROM thread_member WHERE mail_id=?)"
        " AND (input_hash<>'' OR failed_hash IS NOT NULL)",
        ((mid,) for mid in mail_ids),
    )


def is_pending(conn: sqlite3.Connection, value: ThreadInput) -> bool:
    old = conn.execute(
        "SELECT format,input_hash,failed_hash FROM thread_card WHERE thread_id=?", (value.thread_id,)
    ).fetchone()
    if old is not None and int(old["format"]) >= 2:
        return False
    return old is None or value.input_hash not in (old["input_hash"], old["failed_hash"])


def pending_detail_hash(conn: sqlite3.Connection, thread_id: int) -> str | None:
    row = conn.execute(
        "SELECT input_hash FROM thread_card WHERE thread_id=? AND format<2 AND method='llm' AND status='done'"
        " AND detail_hash<>input_hash",
        (thread_id,),
    ).fetchone()
    return str(row[0]) if row is not None else None


def pending_threads(
    conn: sqlite3.Connection,
    state: MailState,
    owners: Collection[str],
    *,
    include_details: bool = False,
    skipped: Collection[str] = (),
) -> list[int]:
    issue_cards = {int(r[0]) for r in conn.execute("SELECT thread_id FROM thread_card WHERE format>=2")}
    details = (
        dict(
            conn.execute(
                "SELECT thread_id,input_hash FROM thread_card"
                " WHERE format<2 AND method='llm' AND status='done' AND detail_hash<>input_hash"
            )
        )
        if include_details
        else {}
    )
    result = []
    for row in conn.execute("SELECT id FROM thread ORDER BY id"):
        tid = int(row[0])
        if tid in issue_cards:
            continue
        value = (
            thread_input(conn, tid, state, owners, skipped=skipped)
            if skipped
            else thread_input(conn, tid, state, owners)
        )
        if value is None:
            # 파일 해석 전에도 스레드를 골라야 복원 구성원의 파일까지 먼저 처리할 수 있다.
            if any(
                state(conn, int(member[0])) == "indexed"
                for member in conn.execute("SELECT mail_id FROM thread_member WHERE thread_id=?", (tid,))
            ):
                result.append(tid)
        elif is_pending(conn, value) or details.get(value.thread_id) == value.input_hash:
            result.append(value.thread_id)
    return result


def stale_mails(conn: sqlite3.Connection, thread_id: int, state: MailState) -> int:
    return sum(
        state(conn, int(row[0])) == "indexed"
        for row in conn.execute(
            "SELECT tm.mail_id FROM thread_member tm WHERE tm.thread_id=? AND NOT EXISTS"
            " (SELECT 1 FROM thread_card_mail cm WHERE cm.thread_id=tm.thread_id AND cm.mail_id=tm.mail_id)",
            (thread_id,),
        )
    )


class CardMaker(_OutsideCalls):
    def __init__(
        self,
        gateway: LlmGateway | None,
        *,
        outside: OutsideWork | None = None,
        acquire: Callable[[], None] | None = None,
        acquire_model: Callable[[str], None] | None = None,
    ) -> None:
        self.gateway = gateway
        self.outside = outside or OutsideWork()
        self.acquire, self.acquire_model = acquire, acquire_model

    def _generate(
        self,
        conn: sqlite3.Connection,
        stage_name: str,
        value: ThreadInput,
        reminder: str,
        validate: Callable[[str], object],
        sent: dict[str, bool] | None = None,
    ) -> LlmResult:
        if self.gateway is None:
            raise RuntimeError("LLM 연결이 없다")
        acquire = partial(self.acquire_model, stage_name) if self.acquire_model else self.acquire
        if acquire:
            self.outside.get(("acquire", stage_name), acquire, thread=False)
        stage = load_stage(self.gateway.config, stage_name)
        budget = (
            self.gateway.input_chars(stage_name)
            - len(stage.system_prompt or "")
            - len(stage.retry_prompt or "")
        )

        def messages(limit: int, *, record: bool = True) -> list[BaseMessage]:
            material, truncated = assemble(
                value.title, value.people, value.members, max(0, min(budget, limit) - len(wrap("", reminder)))
            )
            if record and sent is not None:
                sent["truncated"] = truncated
            return [HumanMessage(wrap(material, reminder))]

        return self._invoke(conn, stage_name, messages(budget, record=False), validate=validate, fit=messages)

    def process_item(self, ctx: BatchContext, value: ThreadInput) -> None:
        if (
            ctx.conn.execute(
                "SELECT 1 FROM thread_card WHERE thread_id=? AND format>=2", (value.thread_id,)
            ).fetchone()
            is not None
        ):
            return
        try:
            card = rule_card(value.members)
            method, model, run_id = "rule", None, None
            sent = self.outside.remember(("card_sent", value.thread_id), lambda: {"truncated": False})
            if card is None:
                if self.gateway is None:
                    return
                method = "llm"
                result = self._generate(
                    ctx.conn,
                    THREAD_STAGE,
                    value,
                    REMINDER,
                    lambda text: check_reply(text, len(value.members)),
                    sent,
                )
                model, run_id = result.model, result.ai_run_id
                if result.status != "done":
                    self._failed(ctx, value, model, run_id)
                    return
                card = build_card(check_reply(result.text, len(value.members)), value.members, value.people)
            # 모델 호출 동안 삭제·대체된 구성원의 글을 다시 저장하지 않는다.
            if not _members_exist(ctx.conn, value):
                return
            self._save(ctx.conn, value, card, method, model, run_id, sent["truncated"])
            publish(ctx.conn, THREAD_INTERPRETED, {"thread_id": value.thread_id})
            ctx.resolve(CARDS, f"thread:{value.thread_id}")
        except LlmUnavailable:
            raise
        except Exception:
            self._failed(ctx, value)

    def process_detail(self, ctx: BatchContext, value: ThreadInput) -> int | None:
        """현재 카드에 상세를 저장하고 글자 수를 돌려준다."""
        if (
            self.gateway is None
            or ctx.conn.execute(
                "SELECT 1 FROM thread_card WHERE thread_id=? AND format>=2", (value.thread_id,)
            ).fetchone()
            is not None
        ):
            return None
        try:
            result = self._generate(ctx.conn, DETAIL_STAGE, value, DETAIL_REMINDER, detail_reply)
        except LlmUnavailable:
            raise
        except Exception:
            result = None  # 카드와 같은 방식으로 항목 실패를 내용 없는 코드로 기록한다.
        detail, clipped = detail_reply(result.text) if result and result.status == "done" else ("", False)
        if not _members_exist(ctx.conn, value):
            return None
        saved = ctx.conn.execute(
            "UPDATE thread_card SET detail=?,detail_hash=? WHERE thread_id=? AND format<2"
            " AND method='llm' AND status='done' AND input_hash=? AND detail_hash<>input_hash",
            (detail, value.input_hash, value.thread_id, value.input_hash),
        )
        if not saved.rowcount:
            return None
        if clipped and result is not None:
            record_run_counts(ctx.conn, result.ai_run_id, detail_clipped=1)
        item = f"thread:{value.thread_id}"
        if detail:
            ctx.resolve(DETAIL_STAGE, item)
        else:
            ctx.record_failure(DETAIL_STAGE, item, "스레드 카드 상세 만들기 실패")
        return len(detail)

    @staticmethod
    def _failed(
        ctx: BatchContext, value: ThreadInput, model: str | None = None, run_id: int | None = None
    ) -> None:
        if not _members_exist(ctx.conn, value):
            return
        ctx.conn.execute(
            "INSERT INTO thread_card(thread_id,status,method,input_hash,failed_hash,format,mail_count,"
            "model,ai_run_id,created_at) VALUES (?,'failed','llm',?,?,?,?,?,?,?)"
            " ON CONFLICT(thread_id) DO UPDATE SET failed_hash=excluded.failed_hash",
            (
                value.thread_id,
                value.input_hash,
                value.input_hash,
                FORMAT,
                len(value.members),
                model,
                run_id,
                now_utc(),
            ),
        )
        # 실패한 첫 카드도 구성원을 기록해야 완전 삭제 시 같은 트랜잭션에서 찾아 지울 수 있다.
        if (
            ctx.conn.execute(
                "SELECT status FROM thread_card WHERE thread_id=?", (value.thread_id,)
            ).fetchone()[0]
            == "failed"
        ):
            ctx.conn.executemany(
                "INSERT OR REPLACE INTO thread_card_mail(thread_id,mail_id,line,role,body_hash)"
                " VALUES (?,?,'','other',?)",
                [(value.thread_id, m.mail_id, body_hash(m.source)) for m in value.members],
            )
        ctx.record_failure(CARDS, f"thread:{value.thread_id}", "스레드 카드 만들기 실패")

    @staticmethod
    def _save(
        conn: sqlite3.Connection,
        value: ThreadInput,
        card: Card,
        method: str,
        model: str | None,
        run_id: int | None,
        truncated: bool,
    ) -> None:
        numbers = {m.n: m.mail_id for m in value.members}
        old = {
            int(r["mail_id"]): r
            for r in conn.execute("SELECT * FROM thread_card_mail WHERE thread_id=?", (value.thread_id,))
        }
        frozen = {
            m.n: Line(m.n, old[m.mail_id]["line"], old[m.mail_id]["role"])
            for m in value.members
            if m.mail_id in old
            and old[m.mail_id]["body_hash"] == body_hash(m.source)
            and old[m.mail_id]["line"]
        }
        card = replace(card, lines=keep_lines(card.lines, frozen))
        conn.execute(
            "INSERT INTO thread_card(thread_id,status,method,summary,state,state_mail_id,state_quote,"
            "input_hash,"
            "failed_hash,format,mail_count,truncated,dropped,model,ai_run_id,created_at)"
            " VALUES (?,'done',?,?,?,?,?,?,NULL,?,?,?,?,?,?,?) ON CONFLICT(thread_id) DO UPDATE SET"
            " status='done',method=excluded.method,summary=excluded.summary,detail='',detail_hash='',"
            " state=excluded.state,"
            " state_mail_id=excluded.state_mail_id,state_quote=excluded.state_quote,"
            " input_hash=excluded.input_hash,failed_hash=NULL,format=excluded.format,"
            " mail_count=excluded.mail_count,truncated=excluded.truncated,dropped=excluded.dropped,"
            " model=excluded.model,ai_run_id=excluded.ai_run_id,created_at=excluded.created_at",
            (
                value.thread_id,
                method,
                card.summary,
                card.state,
                numbers.get(card.state_n) if card.state_n is not None else None,
                card.state_quote,
                value.input_hash,
                FORMAT,
                len(value.members),
                int(truncated),
                card.dropped,
                model,
                run_id,
                now_utc(),
            ),
        )
        conn.execute("DELETE FROM thread_card_mail WHERE thread_id=?", (value.thread_id,))
        conn.execute("DELETE FROM thread_card_item WHERE thread_id=?", (value.thread_id,))
        lines = {line.n: line for line in card.lines}
        conn.executemany(
            "INSERT INTO thread_card_mail(thread_id,mail_id,line,role,body_hash) VALUES (?,?,?,?,?)",
            [
                (
                    value.thread_id,
                    m.mail_id,
                    lines[m.n].line if m.n in lines else "",
                    lines[m.n].role if m.n in lines else "other",
                    body_hash(m.source),
                )
                for m in value.members
            ],
        )
        conn.executemany(
            "INSERT INTO thread_card_item VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    value.thread_id,
                    seq,
                    item.kind,
                    item.text,
                    item.owner,
                    item.due,
                    numbers[item.n],
                    item.quote,
                    item.state,
                    numbers.get(item.state_n) if item.state_n is not None else None,
                    item.state_quote,
                )
                for seq, item in enumerate(card.items, 1)
            ],
        )


class ThreadCardsJob:
    """실패 재시도는 시간대를 따르지 않으며, 이번 실행에서 각 카드를 한 번만 시도한다."""

    kind = CARDS

    def __init__(
        self,
        root: Path,
        mail_state: MailState,
        gateway: LlmGateway | None,
        release: Release | None = None,
        *,
        owners: Owners = no_owners,
        batch_size: int = 1,
        acquire: Callable[[], None] | None = None,
        acquire_model: Callable[[str], None] | None = None,
        skip: SkipRule = EMPTY_SKIP,
    ) -> None:
        self.root, self.mail_state, self.owners = root, mail_state, owners
        self.maker = CardMaker(gateway, acquire=acquire, acquire_model=acquire_model)
        self.outside = self.maker.outside
        self.release, self.batch_size = release, batch_size
        self.skip = skip
        self._skipped: frozenset[str] | None = None
        self._pending: list[int] | None = None

    def finish(self) -> None:
        self._pending = None
        self._skipped = None
        self.outside.clear()

    def _skipped_hashes(self, conn: sqlite3.Connection) -> frozenset[str]:
        if self._skipped is None:
            self._skipped = self.skip.skipped_hashes(conn)
        return self._skipped

    def run_batch(self, ctx: BatchContext, cursor: Any | None) -> BatchResult:
        with self.outside.attempt():
            return self._run_batch(ctx, cursor)

    def _run_batch(self, ctx: BatchContext, cursor: Any | None) -> BatchResult:
        from mailmgr.features.interpretation.okf import InterpretationWriter, ThreadCardWriter

        writer = ThreadCardWriter(ctx.conn, self.root, self.mail_state)
        seen = list(cursor or [])
        retry = bool(ctx.params.get("retry_failed"))
        if self._pending is None:
            candidates = (
                [
                    int(r[0])
                    for r in ctx.conn.execute(
                        "SELECT thread_id FROM thread_card"
                        " WHERE format<2 AND (status='failed' OR failed_hash IS NOT NULL)"
                        " ORDER BY thread_id"
                    )
                ]
                if retry
                else pending_threads(
                    ctx.conn, self.mail_state, self.owners(ctx.conn), skipped=self._skipped_hashes(ctx.conn)
                )
            )
            self._pending = [tid for tid in candidates if tid not in seen]
        items = self._pending[: self.batch_size]
        preparing = False
        skipped = self._skipped_hashes(ctx.conn)
        try:
            for tid in items:
                value = self.outside.remember(
                    ("card_input", tid),
                    partial(
                        thread_input,
                        ctx.conn,
                        tid,
                        self.mail_state,
                        self.owners(ctx.conn),
                        skipped=skipped,
                    ),
                )
                if value is None or (self.maker.gateway is None and rule_card(value.members) is None):
                    continue
                if retry:
                    ctx.conn.execute("DELETE FROM thread_card WHERE thread_id=? AND status='failed'", (tid,))
                    ctx.conn.execute("UPDATE thread_card SET failed_hash=NULL WHERE thread_id=?", (tid,))
                self.maker.process_item(ctx, value)
                writer.render(tid)
        except NeedsPreparation:
            preparing = True
            raise
        finally:
            if not preparing and items and self.release and self.maker.gateway:
                self.release(ctx.conn, THREAD_STAGE)
        self._pending = self._pending[len(items) :]
        if not self._pending:
            for tid in writer.prune():
                publish(ctx.conn, THREAD_INTERPRETED, {"thread_id": tid})
            for row in ctx.conn.execute("SELECT thread_id FROM thread_card WHERE status='done' AND format<2"):
                tid = int(row[0])
                if not writer.exists(tid):
                    writer.render(tid)
                    if writer.exists(tid):
                        publish(ctx.conn, THREAD_INTERPRETED, {"thread_id": tid})
            InterpretationWriter(ctx.conn, self.root, self.mail_state).indexes()
        return BatchResult([*seen, *items], len(items), not self._pending, remaining=len(self._pending))
