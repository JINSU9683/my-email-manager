"""상세 인물 카드 LLM 작업(설계: design-docs/person-card-design.md 3절).

상세 대상 사람마다 보낸 메일의 요약(`mail_interpretation.summary`)만 모아 LLM 단계 `person_card`로
업무 요약과 스레드별 역할을 만들어 `person_card`·`person_card_role`에 저장한다.
메일 원문과 첨부 글은 보내지 않는다. 해석 시간대를 따른다.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from typing import Any

from langchain_core.messages import HumanMessage

from mailmgr.core.contacts import SignatureFields, contact_fields, split_signature_rule
from mailmgr.core.jobs import STOP_GRACE_SECONDS, BatchContext, BatchResult, OutsideWork
from mailmgr.core.llm import LlmGateway, LlmUnavailable
from mailmgr.core.store import now_utc
from mailmgr.features.interpretation.domain.window import (
    InterpretationSchedule,
    InterpretationWindow,
    can_start,
)
from mailmgr.features.interpretation.person_targets import detail_targets, eligible_sent_from
from mailmgr.features.interpretation.service import Release, _OutsideCalls

PERSON_CARDS = "interpretation.person_cards"
PERSON_STAGE = "person_card"
PERSON_CARD_FORMAT = 1
SUMMARY_MAX_CHARS = 500
ROLE_MAX_CHARS = 120
DEFAULT_INPUT_CHARS = 12000


@dataclass(frozen=True)
class PersonChunk:
    address: str
    text: str
    thread_ids: tuple[int, ...]
    max_mail_id: int
    is_update: bool


@dataclass(frozen=True)
class PersonCardReply:
    summary: tuple[str, ...]
    roles: dict[int, str]


@dataclass(frozen=True)
class _ThreadMails:
    thread_id: int
    title: str
    first_at: str
    lines: tuple[tuple[int, str], ...]  # (mail_id, "- YYYY-MM-DD summary")


def format_summary_md(lines: Sequence[str]) -> str:
    return "\n".join(f"- {line}" for line in lines if line.strip())


def parse_summary_md(summary_md: str) -> list[str]:
    out: list[str] = []
    for raw in summary_md.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith(("- ", "* ", "• ")):
            line = line[2:].strip()
        if line:
            out.append(line)
    return out


def parse_person_card_reply(text: str, allowed_threads: Collection[int]) -> PersonCardReply:
    """`{"summary":[...],"roles":{"<tid>":"..."}}` 응답을 검증한다.

    입력에 없던 스레드 번호의 역할은 버리고, 빈 요약이나 500자 초과는 ValueError를 낸다.
    """
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.removeprefix("```json").removeprefix("```").removesuffix("```").strip()
    value = json.loads(cleaned)
    if not isinstance(value, dict):
        raise ValueError("인물 카드 응답은 JSON 객체여야 한다")

    raw_summary = value.get("summary")
    if not isinstance(raw_summary, list):
        raise ValueError("summary는 문자열 배열이어야 한다")
    lines: list[str] = []
    for item in raw_summary:
        if not isinstance(item, str):
            raise ValueError("summary 원소는 문자열이어야 한다")
        line = " ".join(item.split()).lstrip("-•* ").strip()
        if line:
            lines.append(line)
    if not lines:
        raise ValueError("업무 요약이 비어 있다")
    if sum(len(line) for line in lines) > SUMMARY_MAX_CHARS:
        raise ValueError(f"업무 요약이 {SUMMARY_MAX_CHARS}자를 넘는다")

    raw_roles = value.get("roles")
    if not isinstance(raw_roles, dict):
        raise ValueError("roles는 객체여야 한다")
    allowed = set(allowed_threads)
    roles: dict[int, str] = {}
    for key, raw_role in raw_roles.items():
        if not isinstance(raw_role, str):
            raise ValueError("역할은 문자열이어야 한다")
        token = str(key).strip()
        if token.startswith("thread:"):
            token = token.removeprefix("thread:").strip()
        try:
            tid = int(token)
        except ValueError:
            continue
        if tid not in allowed:
            # 입력에 없던 스레드 번호는 코드가 버린다(설계 3절).
            continue
        role_text = " ".join(raw_role.split())[:ROLE_MAX_CHARS]
        if role_text:
            roles[tid] = role_text
    return PersonCardReply(tuple(lines), roles)


def _person_header(conn: sqlite3.Connection, address: str, cutoff: str | None = None) -> str:
    row = conn.execute("SELECT names FROM contact WHERE address=?", (address,)).fetchone()
    names = tuple(json.loads(row["names"] or "[]")) if row else ()
    name = names[0] if names else address.split("@")[0]

    has_sf = conn.execute("SELECT 1 FROM sqlite_master WHERE name='signature_fields'").fetchone() is not None
    from_sql, where_sql = eligible_sent_from(conn, cutoff)
    cols = "f.org,f.dept,f.title,f.sig_hash IS NOT NULL" if has_sf else "'','','',0"
    join_f = " LEFT JOIN signature_fields f ON f.sig_hash=cs.sig_hash" if has_sf else ""
    sig_entries: list[tuple[SignatureFields, str | None, int]] = []
    sig_sql = (
        f"SELECT cs.signature,cs.last_at,cs.mail_id,{cols}"  # noqa: S608 - 고정 SQL, 값 바인딩
        " FROM contact_signature cs JOIN mail m ON m.id=cs.mail_id"
        + (" JOIN mail_status s ON s.mail_id=m.id" if "mail_status" in from_sql else "")
        + f"{join_f} WHERE {where_sql} AND cs.address=?"
    )
    for sr in conn.execute(sig_sql, (address,)):
        fields = (
            SignatureFields(sr[3] or "", sr[4] or "", sr[5] or "")
            if sr[6]
            else split_signature_rule(str(sr[0]), names)
        )
        sig_entries.append((fields, sr[1], int(sr[2])))
    cur_fields, _ = contact_fields(sig_entries, names)
    parts = [v for v in (cur_fields.org, cur_fields.dept, cur_fields.title) if v]
    return f"사람: {name} ({' · '.join(parts)})" if parts else f"사람: {name}"


def _format_prior(
    summary: Sequence[str],
    roles: Mapping[int, str],
    *,
    focus_threads: Collection[int] = (),
    max_roles_chars: int = 2000,
) -> str:
    if not summary and not roles:
        return ""
    lines = ["[이전 카드]"]
    if summary:
        lines.append("업무 요약:")
        lines.extend(f"- {s}" for s in summary)
    if roles and max_roles_chars > 0:
        # 이번 묶음에 다시 나온 스레드의 기존 역할을 먼저, 나머지는 최근 번호 순으로 넣는다.
        focus = set(focus_threads)
        ordered = sorted(roles.items(), key=lambda kv: (kv[0] not in focus, -kv[0]))
        role_lines: list[str] = []
        used = 0
        for tid, role in ordered:
            entry = f"- [스레드 {tid}] {role}"
            if used + len(entry) + 1 > max_roles_chars:
                break
            role_lines.append(entry)
            used += len(entry) + 1
        if role_lines:
            lines.append("기존 역할:")
            lines.extend(role_lines)
    return "\n".join(lines)


def _sent_thread_groups(
    conn: sqlite3.Connection,
    address: str,
    *,
    since_mail_id: int | None,
    cutoff: str | None = None,
) -> tuple[list[_ThreadMails], bool, int]:
    """(스레드별 요약 묶음, 요약 대기 메일 존재 여부, 최대 메일 번호)."""
    from_sql, where_sql = eligible_sent_from(conn, cutoff)
    since = " AND m.id>?" if since_mail_id is not None else ""
    args: list[object] = [address]
    if since_mail_id is not None:
        args.append(since_mail_id)
    time_expr = "COALESCE(NULLIF(m.sent_at,''),NULLIF(m.received_at,''),m.created_at,'')"
    rows = conn.execute(
        "SELECT m.id, tm.thread_id,"
        " COALESCE(NULLIF(t.title,''), NULLIF(m.subject,''), '(제목 없음)') AS title,"
        f" {time_expr} AS at, mi.status AS mi_status, COALESCE(mi.summary,'') AS summary"
        f" {from_sql}"
        " LEFT JOIN thread_member tm ON tm.mail_id=m.id"
        " LEFT JOIN thread t ON t.id=tm.thread_id"
        " LEFT JOIN mail_interpretation mi ON mi.mail_id=m.id"
        f" WHERE {where_sql} AND lower(m.sender_address)=?{since}"
        " ORDER BY at ASC, m.id ASC",
        args,
    ).fetchall()

    if not rows:
        return [], False, 0

    max_mid = max(int(r["id"]) for r in rows)
    # 요약이 아직 끝나지 않은 메일이 있으면 이 사람을 다음 차례로 미룬다(Review Focus #4).
    if any(r["mi_status"] != "done" for r in rows):
        return [], True, max_mid

    by_thread: dict[int, tuple[str, str, list[tuple[int, str]]]] = {}
    for r in rows:
        if r["thread_id"] is None:
            continue
        tid = int(r["thread_id"])
        title = " ".join(str(r["title"] or "(제목 없음)").split())
        at = str(r["at"] or "")
        day = at[:10] if len(at) >= 10 else at
        summary = " ".join(str(r["summary"] or "").split())
        if not summary:
            continue
        line = f"- {day} {summary}" if day else f"- {summary}"
        if tid not in by_thread:
            by_thread[tid] = (title, at, [(int(r["id"]), line)])
        else:
            by_thread[tid][2].append((int(r["id"]), line))

    groups = [
        _ThreadMails(tid, title, first_at, tuple(lines))
        for tid, (title, first_at, lines) in by_thread.items()
    ]
    groups.sort(key=lambda g: (g.first_at, g.thread_id))
    return groups, False, max_mid


def _pack_one_chunk(
    address: str,
    header: str,
    prior: str,
    groups: Sequence[_ThreadMails],
    start: int,
    budget: int,
    *,
    is_update: bool,
) -> tuple[PersonChunk, int]:
    """`groups[start:]`에서 `budget` 안에 들어가는 한 묶음을 만들고 다음 인덱스를 돌려준다."""
    prefix_parts = [header]
    if prior:
        prefix_parts.append(prior)
    prefix = "\n\n".join(prefix_parts)
    if len(prefix) >= budget:
        prefix = prefix[: max(1, budget - 200)]

    blocks: list[str] = []
    tids: list[int] = []
    max_mid = 0
    used = len(prefix)
    idx = start

    while idx < len(groups):
        g = groups[idx]
        block = f"thread:{g.thread_id} {g.title}\n" + "\n".join(line for _, line in g.lines)
        addition = len(block) + 2
        if blocks and used + addition > budget:
            break
        if not blocks and used + addition > budget:
            # 스레드 하나가 예산을 넘으면 가능한 메일 줄까지만 담고 잘라 낸다.
            avail = max(80, budget - used - 2)
            head = f"thread:{g.thread_id} {g.title}"
            fitted = [head]
            cur_len = len(head)
            for mid, line in g.lines:
                if cur_len + len(line) + 1 > avail:
                    if len(fitted) == 1:
                        fitted.append(line[: max(20, avail - cur_len - 1)])
                        max_mid = max(max_mid, mid)
                    break
                fitted.append(line)
                cur_len += len(line) + 1
                max_mid = max(max_mid, mid)
            blocks.append("\n".join(fitted))
            tids.append(g.thread_id)
            idx += 1
            break
        blocks.append(block)
        tids.append(g.thread_id)
        max_mid = max(max_mid, *(mid for mid, _ in g.lines))
        used += addition
        idx += 1

    text = prefix + "\n\n" + "\n\n".join(blocks)
    return PersonChunk(address, text, tuple(tids), max_mid, is_update), idx


def _load_existing_card(conn: sqlite3.Connection, address: str) -> tuple[list[str], dict[int, str]]:
    row = conn.execute(
        "SELECT summary_md FROM person_card WHERE address=? AND status='done'", (address,)
    ).fetchone()
    if row is None:
        return [], {}
    summary = parse_summary_md(str(row["summary_md"] or ""))
    roles = {
        int(r["thread_id"]): str(r["role"])
        for r in conn.execute("SELECT thread_id, role FROM person_card_role WHERE address=?", (address,))
    }
    return summary, roles


def person_input(
    conn: sqlite3.Connection,
    address: str,
    *,
    since_mail_id: int | None,
    budget: int = DEFAULT_INPUT_CHARS,
    cutoff: str | None = None,
) -> list[PersonChunk]:
    """한 사람의 LLM 입력 묶음 목록(오래된 스레드 순, 각 묶음 `<= budget`자).

    요약이 아직 없는 메일이 있으면 빈 목록을 돌려준다.
    """
    addr = address.strip().lower()
    groups, waiting, _ = _sent_thread_groups(conn, addr, since_mail_id=since_mail_id, cutoff=cutoff)
    if waiting or not groups:
        return []
    header = _person_header(conn, addr, cutoff)
    is_update = since_mail_id is not None
    prior_summary, prior_roles = _load_existing_card(conn, addr) if is_update else ([], {})
    max_roles_chars = min(2000, max(200, budget // 5))

    chunks: list[PersonChunk] = []
    idx = 0
    while idx < len(groups):
        if is_update:
            prior = _format_prior(
                prior_summary,
                prior_roles,
                focus_threads=[g.thread_id for g in groups[idx:]],
                max_roles_chars=max_roles_chars,
            )
        elif idx > 0:
            # 분할 호출 추정 시 2번째 묶음부터 이전 카드 자리(약 15%)를 예비한다.
            reserve = min(1500, budget // 6)
            prior = ""
            chunk, next_idx = _pack_one_chunk(
                addr, header, prior, groups, idx, max(500, budget - reserve), is_update=False
            )
            chunks.append(chunk)
            idx = next_idx
            continue
        else:
            prior = ""
        chunk, next_idx = _pack_one_chunk(addr, header, prior, groups, idx, budget, is_update=is_update)
        chunks.append(chunk)
        idx = next_idx
    return chunks


class PersonCardsJob(_OutsideCalls):
    kind = PERSON_CARDS

    def __init__(
        self,
        gateway: LlmGateway | None,
        release: Release | None = None,
        *,
        owners: Callable[[], Collection[str]] = lambda: (),
        min_direct: Callable[[], int] = lambda: 5,
        input_chars: Callable[[], int] = lambda: DEFAULT_INPUT_CHARS,
        cutoff: Callable[[], str | None] = lambda: None,
        window: InterpretationWindow | InterpretationSchedule | None = None,
        acquire_model: Callable[[str], None] | None = None,
        clock: Callable[[], datetime] = datetime.now,
        outside: OutsideWork | None = None,
        stop_grace: float = STOP_GRACE_SECONDS,
    ) -> None:
        self.gateway = gateway
        self.release = release
        self.owners = owners
        self.min_direct = min_direct
        self.input_chars = input_chars
        self.cutoff = cutoff
        self.acquire_model = acquire_model
        self.window = window or InterpretationWindow()
        self.clock = clock
        self.outside = outside or OutsideWork(stop_grace)
        self._called = False

    def finish(self) -> None:
        self.outside.clear()
        self._called = False

    def run_batch(self, ctx: BatchContext, cursor: Any | None) -> BatchResult:
        with self.outside.attempt():
            return self._run_batch(ctx, cursor)

    def _sync_hidden(self, conn: sqlite3.Connection, target_set: set[str]) -> None:
        now = now_utc()
        for row in conn.execute("SELECT address, hidden FROM person_card").fetchall():
            addr = str(row["address"])
            want_hidden = 0 if addr in target_set else 1
            if int(row["hidden"]) != want_hidden:
                conn.execute(
                    "UPDATE person_card SET hidden=?, updated_at=? WHERE address=?",
                    (want_hidden, now, addr),
                )

    def _candidates(
        self,
        conn: sqlite3.Connection,
        targets: Sequence[str],
        *,
        retry: bool,
        seen: set[str],
        cutoff: str | None,
    ) -> list[tuple[str, int | None]]:
        existing = {
            str(r["address"]): (str(r["status"]), int(r["covered_mail_id"] or 0))
            for r in conn.execute("SELECT address, status, covered_mail_id FROM person_card")
        }
        pending: list[tuple[str, int | None]] = []
        for addr in targets:
            if addr in seen:
                continue
            card = existing.get(addr)
            if retry:
                if card is None or card[0] != "failed":
                    continue
                since = card[1] if card[1] > 0 else None
            else:
                if card is None:
                    since = None
                elif card[0] == "done":
                    since = card[1]
                else:
                    # 실패한 카드는 다시 시도(retry_failed)로만 재시도한다.
                    continue
            groups, waiting, _ = _sent_thread_groups(conn, addr, since_mail_id=since, cutoff=cutoff)
            if waiting or not groups:
                continue
            pending.append((addr, since))
        return pending

    def _run_batch(self, ctx: BatchContext, cursor: Any | None) -> BatchResult:
        if self.gateway is None:
            return BatchResult({"deferred": False, "remaining": 0, "seen": []}, 0, True, remaining=0)
        retry = bool(ctx.params.get("retry_failed"))
        state = dict(cursor or {})
        seen_list = list(state.get("seen", []))
        seen_set = set(seen_list)

        my_addresses = frozenset(self.outside.remember(("owners",), lambda: tuple(self.owners())))
        min_dir = int(self.outside.remember(("min_direct",), lambda: int(self.min_direct())))
        budget = int(self.outside.remember(("input_chars",), lambda: int(self.input_chars())))
        cutoff = self.outside.remember(("cutoff",), self.cutoff)

        targets = detail_targets(ctx.conn, my_addresses, min_dir, cutoff=cutoff)
        self._sync_hidden(ctx.conn, set(targets))

        deferred = (
            not retry
            and not ctx.params.get("ignore_window")
            and not self.outside.remember(
                ("window",), lambda: can_start(self.window, self.clock(), ctx.params.get("stop_at"))
            )
        )
        pending = self._candidates(ctx.conn, targets, retry=retry, seen=seen_set, cutoff=cutoff)
        if deferred or not pending:
            if self._called and self.release:
                self.release(ctx.conn, PERSON_STAGE)
                self._called = False
            done = {"deferred": deferred, "remaining": len(pending), "seen": seen_list}
            return BatchResult(done, 0, True, remaining=len(pending))

        addr, since = pending[0]
        self._build_person(ctx, addr, since_mail_id=since, budget=budget, cutoff=cutoff)
        seen_list.append(addr)
        left = len(pending) - 1
        return BatchResult(
            {"deferred": False, "remaining": left, "seen": seen_list}, 1, False, remaining=left
        )

    def _build_person(
        self,
        ctx: BatchContext,
        address: str,
        *,
        since_mail_id: int | None,
        budget: int,
        cutoff: str | None,
    ) -> None:
        conn = ctx.conn
        groups, waiting, max_mid = _sent_thread_groups(
            conn, address, since_mail_id=since_mail_id, cutoff=cutoff
        )
        if waiting or not groups:
            return
        header = _person_header(conn, address, cutoff)
        is_update = since_mail_id is not None
        prior_summary, prior_roles = _load_existing_card(conn, address) if is_update else ([], {})
        max_roles_chars = min(2000, max(200, budget // 5))

        if self.acquire_model:
            self.outside.get(
                ("acquire", PERSON_STAGE), partial(self.acquire_model, PERSON_STAGE), thread=False
            )

        cur_summary: list[str] = list(prior_summary)
        cur_roles: dict[int, str] = dict(prior_roles)
        updated_roles: dict[int, tuple[str, int]] = {}
        last_model: str | None = None
        last_run_id: int | None = None
        hasher = hashlib.sha256()

        idx = 0
        try:
            while idx < len(groups):
                prior = (
                    _format_prior(
                        cur_summary,
                        cur_roles,
                        focus_threads=[g.thread_id for g in groups[idx:]],
                        max_roles_chars=max_roles_chars,
                    )
                    if (is_update or idx > 0)
                    else ""
                )
                chunk, next_idx = _pack_one_chunk(
                    address, header, prior, groups, idx, budget, is_update=is_update or idx > 0
                )
                hasher.update(chunk.text.encode("utf-8"))
                allowed = set(chunk.thread_ids)
                result = self._invoke(
                    conn,
                    PERSON_STAGE,
                    [HumanMessage(chunk.text)],
                    validate=partial(parse_person_card_reply, allowed_threads=allowed),
                )
                self._called = True
                last_model, last_run_id = result.model, result.ai_run_id
                if result.status != "done":
                    self._record_failed(ctx, address, last_model, last_run_id)
                    return
                parsed = parse_person_card_reply(result.text, allowed)
                cur_summary = list(parsed.summary)
                for tid, role_text in parsed.roles.items():
                    cur_roles[tid] = role_text
                    updated_roles[tid] = (role_text, chunk.max_mail_id)
                idx = next_idx
        except LlmUnavailable:
            raise
        except Exception:
            self._record_failed(ctx, address, last_model, last_run_id)
            return

        now = now_utc()
        summary_md = format_summary_md(cur_summary)
        digest = hasher.hexdigest()
        conn.execute(
            "INSERT INTO person_card"
            "(address,status,summary_md,covered_mail_id,input_hash,model,ai_run_id,format,hidden,"
            "created_at,updated_at) VALUES (?,'done',?,?,?,?,?,?,0,?,?)"
            " ON CONFLICT(address) DO UPDATE SET"
            " status='done', summary_md=excluded.summary_md,"
            " covered_mail_id=excluded.covered_mail_id, input_hash=excluded.input_hash,"
            " model=excluded.model, ai_run_id=excluded.ai_run_id,"
            " format=excluded.format, hidden=0, updated_at=excluded.updated_at",
            (
                address,
                summary_md,
                max_mid,
                digest,
                last_model,
                last_run_id,
                PERSON_CARD_FORMAT,
                now,
                now,
            ),
        )
        # 고칠 때는 이번 입력에 포함된 스레드 역할만 갱신하고 나머지는 건드리지 않는다.
        for tid, (role_text, mail_id) in updated_roles.items():
            conn.execute(
                "INSERT INTO person_card_role(address,thread_id,role,updated_mail_id)"
                " VALUES (?,?,?,?)"
                " ON CONFLICT(address,thread_id) DO UPDATE SET"
                " role=excluded.role, updated_mail_id=excluded.updated_mail_id",
                (address, tid, role_text, mail_id),
            )
        ctx.resolve(PERSON_CARDS, f"person:{address}")

    @staticmethod
    def _record_failed(ctx: BatchContext, address: str, model: str | None, run_id: int | None) -> None:
        now = now_utc()
        ctx.conn.execute(
            "INSERT INTO person_card"
            "(address,status,summary_md,covered_mail_id,input_hash,model,ai_run_id,format,hidden,"
            "created_at,updated_at) VALUES (?,'failed','',0,'',?,?,?,0,?,?)"
            " ON CONFLICT(address) DO UPDATE SET"
            " status='failed', model=excluded.model, ai_run_id=excluded.ai_run_id,"
            " updated_at=excluded.updated_at",
            (address, model, run_id, PERSON_CARD_FORMAT, now, now),
        )
        ctx.record_failure(PERSON_CARDS, f"person:{address}", "인물 카드 만들기 실패")
