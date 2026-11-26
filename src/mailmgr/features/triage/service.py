"""등재 판정과 판단 요청(등재 판정 설계). 수집 모듈의 표는 읽기만 한다."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, tzinfo
from functools import partial
from typing import Any

from langchain_core.messages import HumanMessage

from mailmgr.core.config import ConfigStore, default_config_store
from mailmgr.core.config.profile import load_profile
from mailmgr.core.events import (
    DECISION_ANSWERED,
    MAIL_NORMALIZED,
    MAIL_TRIAGED,
    advance,
    cursor_of,
    fetch,
    mark_done,
    pending_count,
    publish,
    unfinished,
    unfinished_ids,
)
from mailmgr.core.jobs import STOP_GRACE_SECONDS, BatchContext, BatchResult, call_with_stop
from mailmgr.core.llm import DataClass, LlmGateway, LlmResult, load_stage
from mailmgr.core.store import now_utc
from mailmgr.features.triage.domain.rules import (
    REUSE_CONFIDENCE,
    STATES,
    Decision,
    MailFacts,
    is_noreply,
    llm_decision,
    llm_prompt,
    parse_llm_reply,
    rule_decision,
    template_key,
)
from mailmgr.features.triage.domain.user_rules import UserRule, first_rule, matches, owner_recipient
from mailmgr.features.triage.mailbox import owner_identity
from mailmgr.features.triage.user_rules import load_rules, save_sender_rule

TRIAGE = "triage.classify"
SUBSCRIBER = "triage"
LLM_STAGE = "triage"
DAILY_LIMIT = 10
EXPIRE_AFTER = timedelta(days=7)

# LLM 호출: (연결, 메일 정보) → (응답 글, 실행 기록 번호). 시험에서는 가짜로 바꾼다.
Classifier = Callable[[sqlite3.Connection, MailFacts], tuple[str, int | None]]
# 쓰기 트랜잭션 안에서 미리 받은 응답을 저장한다: (쓰기 연결) → (응답 글, 실행 기록 번호).
SaveReply = Callable[[sqlite3.Connection], tuple[str, int | None]]
LLM_FAILED_REPLY = '{"state":"indexed","confidence":0,"reason":"LLM failed"}'


class GatewayClassifier:
    """게이트웨이로 부르는 분류기.

    바로 부르면(판단 응답의 다시 판정 등) 지금처럼 한 번에 처리한다. 등재 판정 작업은 `begin`으로 나눠
    GPU 자리 잡기(작업 스레드)·모델 호출(보조 스레드, DB 없음)·실행 기록 저장(쓰기 트랜잭션)을 따로 한다.
    """

    def __init__(
        self,
        gateway: LlmGateway,
        acquire: Callable[[], None] | None = None,
        loaded: Callable[[sqlite3.Connection], None] | None = None,
    ) -> None:
        self.gateway, self.acquire, self.loaded = gateway, acquire, loaded

    def __call__(self, conn: sqlite3.Connection, facts: MailFacts) -> tuple[str, int | None]:
        if self.acquire:
            self.acquire()
        res = self.gateway.invoke(
            conn,
            LLM_STAGE,
            [HumanMessage(llm_prompt(facts))],
            DataClass.COMPANY_MAIL,
            validate=parse_llm_reply,
            fit=lambda limit: [HumanMessage(llm_prompt(facts, limit))],
        )
        return self._reply(conn, res)

    def begin(self, facts: MailFacts) -> Callable[[], SaveReply]:
        """작업 스레드에서 GPU 자리를 잡고 호출을 준비한다. 돌려준 함수가 모델을 부른다."""
        if self.acquire:
            self.acquire()
        call = self.gateway.prepare(
            LLM_STAGE,
            [HumanMessage(llm_prompt(facts))],
            DataClass.COMPANY_MAIL,
            validate=parse_llm_reply,
            fit=lambda limit: [HumanMessage(llm_prompt(facts, limit))],
        )

        def work() -> SaveReply:
            detached = call.run_detached()
            return lambda conn: self._reply(conn, detached.save(conn))

        return work

    def _reply(self, conn: sqlite3.Connection, res: LlmResult) -> tuple[str, int | None]:
        if self.loaded:
            self.loaded(conn)
        return (res.text if res.status == "done" else LLM_FAILED_REPLY), res.ai_run_id


def gateway_classifier(
    gateway: LlmGateway,
    acquire: Callable[[], None] | None = None,
    *,
    loaded: Callable[[sqlite3.Connection], None] | None = None,
) -> GatewayClassifier:
    return GatewayClassifier(gateway, acquire, loaded)


def _begin(classify: Classifier, facts: MailFacts, conn: sqlite3.Connection) -> Callable[[], SaveReply]:
    """모델 호출을 쓰기 트랜잭션 밖에서 할 함수로 만든다. 예외는 저장 때(항목 격리 안에서) 다시 낸다."""
    work: Callable[[], SaveReply]
    try:
        work = (
            classify.begin(facts)
            if isinstance(classify, GatewayClassifier)
            else partial(_plain_reply, classify, conn, facts)
        )
    except Exception as exc:
        work = partial(_failing, exc)

    def guarded() -> SaveReply:
        try:
            return work()
        except Exception as exc:
            return partial(_raise, exc)

    return guarded


def _plain_reply(classify: Classifier, conn: sqlite3.Connection, facts: MailFacts) -> SaveReply:
    reply = classify(conn, facts)
    return lambda _conn: reply


def _failing(error: Exception) -> SaveReply:
    return partial(_raise, error)


def _raise(error: Exception, _conn: sqlite3.Connection) -> tuple[str, int | None]:
    raise error


def current_state(conn: sqlite3.Connection, mail_id: int) -> str | None:
    """메일 Markdown 등이 쓰는 현재 등재 상태. 아직 판정 전이면 None."""
    row = conn.execute("SELECT state FROM mail_status WHERE mail_id = ?", (mail_id,)).fetchone()
    return str(row[0]) if row is not None and row[0] is not None else None


@contextmanager
def publishing_changes(conn: sqlite3.Connection, mail_ids: Iterable[int]) -> Iterator[None]:
    """블록 안에서 바뀐 메일의 현재 상태를 비교해 바뀐 메일만 `mail.triaged`를 발행한다."""
    ids = sorted(set(mail_ids))
    before = {i: current_state(conn, i) for i in ids}
    yield
    for i in ids:
        after = current_state(conn, i)
        if after != before[i]:
            publish(conn, MAIL_TRIAGED, {"mail_id": i, "state": after, "previous": before[i]})


class Triager:
    def __init__(
        self, conn: sqlite3.Connection, classify: Classifier | None, config: ConfigStore | None = None
    ) -> None:
        self.config = config or default_config_store()
        self.conn = conn
        self.classify = classify
        self._detected_owners: set[str] | None = None
        self._templates: dict[tuple[str, str], set[int]] | None = None
        self._user_rules: list[UserRule] | None = None
        # 쓰기 트랜잭션 밖에서 미리 받은 LLM 응답: 메일 번호 → (그때의 메일 정보, 저장 함수)
        self.prepared: dict[int, tuple[MailFacts, SaveReply]] = {}

    # --- 사실 읽기 -------------------------------------------------------------------------
    def owners(self) -> set[str]:
        """현재 프로필과 보낸 편지함에서 감지한 사용자 주소."""
        if self._detected_owners is None:
            self._detected_owners = set(owner_identity(self.conn, self.config).detected_addresses)
        return self._detected_owners | set(load_profile(self.config).addresses)

    def _from_owner(self, mail: sqlite3.Row) -> bool:
        return (mail["sender_address"] or "").lower() in self.owners()

    def _markers(self, mail_id: int) -> list[str]:
        return [
            str(r[0])
            for r in self.conn.execute("SELECT marker FROM mail_marker WHERE mail_id = ?", (mail_id,))
        ]

    def _thread_of(self, mail_id: int) -> int | None:
        row = self.conn.execute(
            "SELECT thread_id FROM thread_member WHERE mail_id = ?", (mail_id,)
        ).fetchone()
        return int(row[0]) if row else None

    def _conversation(self, thread_id: int | None) -> bool:
        """사용자가 보낸 메일이나 사람이 보낸 회신이 있는 스레드."""
        # 다음 물결의 원본에는 자동 발송 표시가 아직 없으므로 정규화한 메일만 근거로 쓴다.
        if thread_id is None:
            return False
        for r in self.conn.execute(
            "SELECT m.id, m.sender_address, tm.parent_mail_id FROM thread_member tm"
            " JOIN mail m ON m.id = tm.mail_id JOIN mail_body b ON b.mail_id=m.id"
            " WHERE tm.thread_id = ? AND m.is_restored = 0",
            (thread_id,),
        ):
            if (r["sender_address"] or "").lower() in self.owners():
                return True
            if (
                r["parent_mail_id"] is not None
                and not is_noreply(r["sender_address"])
                and not self._markers(r["id"])
            ):
                return True
        return False

    def _latest(self, mail_id: int) -> sqlite3.Row | None:
        row: sqlite3.Row | None = self.conn.execute(
            "SELECT * FROM triage_result WHERE mail_id = ? ORDER BY id DESC LIMIT 1", (mail_id,)
        ).fetchone()
        return row

    def _historical_llm_decision(self, mail_id: int) -> Decision | None:
        """규칙에 가려진 자기 LLM 판정도 복원한다. 모델·판단 요청을 새로 만들지 않는다."""
        row = self.conn.execute(
            "SELECT * FROM triage_result WHERE mail_id=?"
            " AND (decided_by='llm' OR rule_id='llm_unsure') ORDER BY id DESC LIMIT 1",
            (mail_id,),
        ).fetchone()
        if row is None:
            return None
        decision = Decision(row["state"], row["decided_by"], row["rule_id"], row["confidence"], row["reason"])
        return _with_run(decision, row["ai_run_id"]) if row["ai_run_id"] is not None else decision

    def _facts(self, mail: sqlite3.Row) -> MailFacts:
        rec = self.conn.execute(
            "SELECT kind, name, address FROM recipient WHERE mail_id = ?", (mail["id"],)
        ).fetchall()
        body = self.conn.execute(
            "SELECT new_body_md FROM mail_body WHERE mail_id = ?", (mail["id"],)
        ).fetchone()
        attachments = self.conn.execute(
            "SELECT filename FROM attachment WHERE mail_id=? AND is_inline=0 ORDER BY ordinal", (mail["id"],)
        ).fetchall()
        to_owner = any(owner_recipient(r["kind"], r["address"], "to", self.owners()) for r in rec)
        return MailFacts(
            sender_name=mail["sender_name"],
            sender_address=mail["sender_address"],
            subject=mail["subject"],
            recipients=len(rec),
            to_owner=to_owner,
            attachments=[str(r[0]) for r in attachments if r[0]],
            body_md=body[0] if body else "",
            recipient_text=tuple(
                f"{r['name'] or ''} <{r['address'] or ''}>" for r in rec if r["kind"] in ("to", "cc")
            ),
            folders=tuple(
                str(r[0])
                for r in self.conn.execute(
                    "SELECT f.path FROM mail_copy c JOIN folder f ON f.id=c.folder_id WHERE c.mail_id=?",
                    (mail["id"],),
                )
            ),
            cc_owner=any(owner_recipient(r["kind"], r["address"], "cc", self.owners()) for r in rec),
            only_owner=len(rec) == 1 and to_owner,
            has_attachments=bool(attachments),
        )

    # --- 판정 ------------------------------------------------------------------------------
    def triage(self, mail_id: int, *, reapply: bool = False) -> None:
        """메일 하나를 판정하고, 같은 스레드에서 승격할 메일을 함께 고친다."""
        mail = self.conn.execute("SELECT * FROM mail WHERE id = ?", (mail_id,)).fetchone()
        if mail is None:
            return
        thread_id = self._thread_of(mail_id)
        siblings = (
            [
                int(r[0])
                for r in self.conn.execute(
                    "SELECT mail_id FROM thread_member WHERE thread_id = ?", (thread_id,)
                )
            ]
            if thread_id is not None
            else []
        )
        # 이 메일이 인용한 복원된 메일: 인용한 메일의 상태를 따르므로 함께 다시 정한다
        quoted = [
            int(r[0])
            for r in self.conn.execute(
                "SELECT DISTINCT b.quoted_mail_id FROM body_block b JOIN mail m ON m.id = b.quoted_mail_id"
                " WHERE b.mail_id = ? AND m.is_restored = 1",
                (mail_id,),
            )
        ]
        with publishing_changes(self.conn, [mail_id, *siblings, *quoted]):
            if mail["is_restored"]:
                self._triage_restored(mail_id)
            else:
                self._triage_mail(mail, thread_id, reapply=reapply)
            if self._conversation(thread_id):
                for sid in siblings:
                    self._upgrade(sid)
            for rid in quoted:
                self._triage_restored(rid)

    def _automatic_decision(
        self, mail: sqlite3.Row, thread_id: int | None, facts: MailFacts
    ) -> Decision | None:
        rule = first_rule(
            self._user_rules if self._user_rules is not None else load_rules(self.config), facts
        )
        if rule:
            return Decision(rule.state, "rule", f"user_rule:{rule.id}", reason=rule.name)
        return rule_decision(
            sender_rule=None,
            from_owner=self._from_owner(mail),
            markers=self._markers(mail["id"]),
            noreply=is_noreply(mail["sender_address"]),
            conversation=self._conversation(thread_id),
        )

    def _plan(
        self, mail: sqlite3.Row, thread_id: int | None, *, reapply: bool
    ) -> tuple[MailFacts, Decision | None, sqlite3.Row | None] | None:
        """LLM 없이 정할 수 있는 만큼 정한다. None이면 건너뛰고, 판정이 None이면 LLM에 묻는다."""
        mail_id = int(mail["id"])
        source = self.conn.execute("SELECT source FROM mail_status WHERE mail_id=?", (mail_id,)).fetchone()
        if source and source[0] in ("user", "decision"):
            return None
        facts = self._facts(mail)
        decision = self._automatic_decision(mail, thread_id, facts)
        latest = self._latest(mail_id)
        if decision is None:
            if not reapply and latest is not None and latest["decided_by"] == "thread_inherit":
                return None  # 기존 정규화 경로의 대화 상속 보호를 유지한다.
            decision = self._historical_llm_decision(mail_id) or self._reuse_llm(mail)
        return facts, decision, latest

    def pending_llm(self, mail_id: int, *, reapply: bool = False) -> MailFacts | None:
        """지금 판정하면 LLM을 부를 메일이면 그 메일 정보. 쓰지 않으므로 읽기 연결에서 불러도 된다."""
        if self.classify is None:
            return None
        mail = self.conn.execute("SELECT * FROM mail WHERE id = ?", (mail_id,)).fetchone()
        if mail is None or mail["is_restored"]:
            return None
        plan = self._plan(mail, self._thread_of(mail_id), reapply=reapply)
        return plan[0] if plan is not None and plan[1] is None else None

    def _triage_mail(self, mail: sqlite3.Row, thread_id: int | None, *, reapply: bool = False) -> None:
        plan = self._plan(mail, thread_id, reapply=reapply)
        if plan is None:
            return
        facts, decision, latest = plan
        if decision is None:
            decision = self._ask_llm(mail, facts)
        self._record(int(mail["id"]), decision, latest)
        if decision.ask:
            self._open_request(mail, decision)

    def _ask_llm(self, mail: sqlite3.Row, facts: MailFacts) -> Decision:
        if self.classify is None:
            return Decision("indexed", "default", "llm_unavailable")
        ready = self.prepared.pop(int(mail["id"]), None)
        if ready is not None and ready[0] == facts:
            text, run_id = ready[1](self.conn)
        else:
            # 미리 받은 응답이 없거나 그 뒤 메일 정보가 바뀌었으면 지금 부른다(드문 경쟁).
            text, run_id = self.classify(self.conn, facts)
        d = llm_decision(parse_llm_reply(text))
        return d if run_id is None else _with_run(d, run_id)

    def _template_candidates(self) -> dict[tuple[str, str], set[int]]:
        if self._templates is None:
            self._templates = {}
            for r in self.conn.execute(
                "SELECT DISTINCT m.id, m.sender_address, m.subject FROM mail m"
                " JOIN triage_result t ON t.mail_id=m.id"
                " WHERE (t.decided_by='llm' AND t.rule_id IS NULL) OR t.rule_id='llm_unsure'"
            ):
                key = template_key(r["sender_address"], r["subject"])
                if key is not None:
                    self._templates.setdefault(key, set()).add(int(r["id"]))
        return self._templates

    def _reuse_llm(self, mail: sqlite3.Row) -> Decision | None:
        """company_mail 등급의 직접 판정만 재사용한다. 사용자 수정·상충·재사용 연쇄는 막는다."""
        key = template_key(mail["sender_address"], mail["subject"])
        if key is None:
            return None
        candidates = self._template_candidates().get(key, set()) - {int(mail["id"])}
        source = None
        for mid in sorted(candidates):
            row = self.conn.execute(
                "SELECT t.*, s.state AS current_state, s.source, m.sender_address, m.subject,"
                " a.stage AS ai_stage, a.status AS ai_status FROM triage_result t"
                " JOIN mail_status s ON s.mail_id=t.mail_id"
                " JOIN mail m ON m.id=t.mail_id LEFT JOIN ai_run a ON a.id=t.ai_run_id"
                " WHERE t.mail_id=? ORDER BY t.id DESC LIMIT 1",
                (mid,),
            ).fetchone()
            if row is None:  # 실패 항목 savepoint로 되돌린 후보는 무시한다.
                continue
            if template_key(row["sender_address"], row["subject"]) != key:
                continue  # 재정규화로 원천의 주소·제목이 바뀌면 이전 키를 쓰지 않는다.
            if (
                row["decided_by"] != "llm"
                or row["rule_id"] is not None
                or row["source"] != "llm"
                or row["current_state"] != row["state"]
                or row["state"] not in ("record_only", "excluded")
                or (row["confidence"] or 0) < REUSE_CONFIDENCE
                or (
                    row["ai_run_id"] is not None
                    and (row["ai_stage"] != LLM_STAGE or row["ai_status"] != "done")
                )
                or (source is not None and source["state"] != row["state"])
            ):
                return None
            source = row
        if source is None:
            return None
        return Decision(
            source["state"], "llm", f"template_reuse:{source['id']}", source["confidence"], source["reason"]
        )

    def _record(self, mail_id: int, d: Decision, latest: sqlite3.Row | None) -> None:
        if (
            latest is not None
            and latest["state"] == d.state
            and latest["decided_by"] == d.decided_by
            and latest["rule_id"] == d.rule_id
        ):
            return
        self.conn.execute(
            "INSERT INTO triage_result (mail_id, state, decided_by, rule_id, confidence, reason, ai_run_id,"
            " decided_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (mail_id, d.state, d.decided_by, d.rule_id, d.confidence, d.reason, _run_of(d), now_utc()),
        )
        if self._templates is not None and (
            (d.decided_by == "llm" and d.rule_id is None) or d.rule_id == "llm_unsure"
        ):
            mail = self.conn.execute(
                "SELECT sender_address, subject FROM mail WHERE id=?", (mail_id,)
            ).fetchone()
            key = template_key(mail["sender_address"], mail["subject"])
            if key is not None:
                self._templates.setdefault(key, set()).add(mail_id)

    def _upgrade(self, mail_id: int) -> None:
        """대화 중인 스레드: LLM·기본값으로 기록 전용이던 메일을 등재로 올린다(내리지는 않는다)."""
        latest = self._latest(mail_id)
        if latest is None or latest["state"] == "indexed" or latest["decided_by"] not in ("llm", "default"):
            return
        mail = self.conn.execute(
            "SELECT sender_address, is_restored FROM mail WHERE id = ?", (mail_id,)
        ).fetchone()
        if mail["is_restored"] or is_noreply(mail["sender_address"]) or self._markers(mail_id):
            return
        self._record(mail_id, Decision("indexed", "thread_inherit", "conversation"), latest)

    def _restored_users(self, mail_id: int) -> list[int]:
        return [
            int(r[0])
            for r in self.conn.execute(
                "SELECT DISTINCT b.mail_id FROM body_block b JOIN mail m ON m.id = b.mail_id"
                " WHERE b.quoted_mail_id = ? ORDER BY m.sent_at, m.id",
                (mail_id,),
            )
        ]

    def _triage_restored(self, mail_id: int) -> None:
        """복원된 메일은 자기를 인용한 가장 이른 메일의 상태를 따른다."""
        for u in self._restored_users(mail_id):
            state = current_state(self.conn, u)
            if state is not None:
                self._record(
                    mail_id, Decision(state, "rule", "restored_follows_quoting"), self._latest(mail_id)
                )
                return

    # --- 판단 요청 ---------------------------------------------------------------------------
    def _open_request(self, mail: sqlite3.Row, d: Decision) -> None:
        key = (mail["sender_address"] or mail["sender_name"] or "(알 수 없음)").lower()
        row = self.conn.execute(
            "SELECT id FROM decision_request WHERE kind = 'triage_sender' AND group_key = ?"
            " AND status = 'open'",
            (key,),
        ).fetchone()
        if row is None:
            who = mail["sender_name"] or mail["sender_address"] or key
            cur = self.conn.execute(
                "INSERT INTO decision_request (kind, group_key, title, default_state, created_at)"
                " VALUES ('triage_sender', ?, ?, ?, ?)",
                (key, f"{who}의 메일을 어떻게 둘까요?", d.state, now_utc()),
            )
            req_id = cur.lastrowid
        else:
            req_id = int(row[0])
        self.conn.execute(
            "INSERT OR IGNORE INTO decision_request_mail (request_id, mail_id, reason) VALUES (?, ?, ?)",
            (req_id, mail["id"], d.ask),
        )


@dataclass(frozen=True)
class _RunDecision(Decision):
    ai_run_id: int | None = None


def _with_run(d: Decision, run_id: int) -> Decision:
    return _RunDecision(d.state, d.decided_by, d.rule_id, d.confidence, d.reason, d.ask, run_id)


def _run_of(d: Decision) -> int | None:
    return d.ai_run_id if isinstance(d, _RunDecision) else None


# --- 판단함 ------------------------------------------------------------------------------------
def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _parse(iso: str) -> datetime:
    return datetime.fromisoformat(iso.replace("Z", "+00:00"))


def expire_requests(conn: sqlite3.Connection, now: datetime) -> int:
    """보여 준 지 7일이 지난 열린 요청을 만료한다. 기본값(`triage_result`의 default 행)은 그대로 남는다."""
    cur = conn.execute(
        "UPDATE decision_request SET status = 'expired', closed_at = ? WHERE status = 'open'"
        " AND expires_at IS NOT NULL AND expires_at <= ?",
        (_iso(now), _iso(now)),
    )
    return cur.rowcount


def surface_requests(conn: sqlite3.Connection, now: datetime, local_tz: tzinfo | None = None) -> int:
    """오늘 새로 보여 줄 요청을 고른다(하루 최대 10개, 중요한 순서). 새로 보여 준 개수를 돌려준다."""
    expire_requests(conn, now)
    tz = local_tz or datetime.now().astimezone().tzinfo or UTC
    day_start = now.astimezone(tz).replace(hour=0, minute=0, second=0, microsecond=0)
    shown_today = conn.execute(
        "SELECT COUNT(*) FROM decision_request WHERE shown_at >= ?", (_iso(day_start),)
    ).fetchone()[0]
    room = DAILY_LIMIT - int(shown_today)
    if room <= 0:
        return 0
    owners = Triager(conn, None).owners()
    domains = {o.split("@")[-1] for o in owners}
    candidates = []
    for r in conn.execute(
        "SELECT r.id, r.group_key, COUNT(rm.mail_id) AS n, MAX(m.sent_at) AS last_at FROM decision_request r"
        " JOIN decision_request_mail rm ON rm.request_id = r.id JOIN mail m ON m.id = rm.mail_id"
        " WHERE r.status = 'open' AND r.shown_at IS NULL GROUP BY r.id"
    ):
        internal = r["group_key"].split("@")[-1] in domains
        candidates.append((-int(r["n"]), not internal, _neg_time(r["last_at"]), int(r["id"])))
    picked = [c[3] for c in sorted(candidates)[:room]]
    for rid in picked:
        conn.execute(
            "UPDATE decision_request SET shown_at = ?, expires_at = ? WHERE id = ?",
            (_iso(now), _iso(now + EXPIRE_AFTER), rid),
        )
    return len(picked)


def _neg_time(iso: str | None) -> float:
    return -_parse(iso).timestamp() if iso else 0.0


def answer_request(
    conn: sqlite3.Connection,
    request_id: int,
    choice: str,
    *,
    note: str | None = None,
    make_rule: bool = False,
    config: ConfigStore | None = None,
    classify: Classifier | None = None,
) -> None:
    """판단 응답을 저장하고 묶인 메일에 적용한다. 규칙을 만들면 그 보낸 사람의 다른 메일도 다시 판정한다."""
    if choice not in (*STATES, "other"):
        raise ValueError(f"알 수 없는 선택: {choice}")
    req = conn.execute("SELECT * FROM decision_request WHERE id = ?", (request_id,)).fetchone()
    if req is None or req["status"] != "open":
        raise LookupError("열린 판단 요청이 아니다")
    mails = [
        int(r[0])
        for r in conn.execute("SELECT mail_id FROM decision_request_mail WHERE request_id = ?", (request_id,))
    ]
    rule = make_rule and choice != "other"
    with publishing_changes(conn, mails):
        conn.execute(
            "INSERT INTO decision_answer (request_id, choice, note, make_rule, answered_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (request_id, choice, note, int(rule), now_utc()),
        )
        conn.execute(
            "UPDATE decision_request SET status = 'answered', closed_at = ? WHERE id = ?",
            (now_utc(), request_id),
        )
    publish(conn, DECISION_ANSWERED, {"request_id": request_id, "choice": choice})
    if rule:
        save_sender_rule(config or default_config_store(), req["group_key"], choice)
        t = Triager(conn, classify, config)
        for r in conn.execute(
            "SELECT id FROM mail WHERE lower(sender_address) = ? AND is_restored = 0", (req["group_key"],)
        ).fetchall():
            t.triage(int(r[0]))


def set_override(conn: sqlite3.Connection, mail_id: int, state: str) -> None:
    """사용자가 직접 정한 상태(제외함에서 되돌리기, 직접 제외)."""
    if state not in STATES:
        raise ValueError(f"알 수 없는 상태: {state}")
    if conn.execute("SELECT 1 FROM mail WHERE id = ?", (mail_id,)).fetchone() is None:
        raise LookupError("메일이 없다")
    with publishing_changes(conn, [mail_id]):
        conn.execute(
            "INSERT INTO triage_override (mail_id, state, created_at) VALUES (?, ?, ?)"
            " ON CONFLICT(mail_id) DO UPDATE SET state = excluded.state, created_at = excluded.created_at",
            (mail_id, state, now_utc()),
        )


def auto_excluded_since(conn: sqlite3.Connection, since: str | None) -> list[int]:
    """`since` 뒤에 LLM이 자동 제외했고 지금도 제외 상태인 메일(다음 날 알려 줄 대상)."""
    rows = conn.execute(
        "SELECT DISTINCT t.mail_id FROM triage_result t JOIN mail_status s ON s.mail_id = t.mail_id"
        " WHERE t.decided_by = 'llm' AND t.state = 'excluded' AND s.state = 'excluded' AND s.source = 'llm'"
        " AND t.decided_at > ? ORDER BY t.mail_id",
        (since or "",),
    ).fetchall()
    return [int(r[0]) for r in rows]


def get_notice(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM triage_notice WHERE key = ?", (key,)).fetchone()
    return str(row[0]) if row else None


def set_notice(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO triage_notice (key, value) VALUES (?, ?)"
        " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


def suggested_choice(conn: sqlite3.Connection, group_key: str) -> str | None:
    """같은 보낸 사람에 같은 답을 이미 한 적이 있으면 그 답(다음 응답 때 규칙 저장을 권한다)."""
    row = conn.execute(
        "SELECT a.choice, COUNT(*) FROM decision_answer a JOIN decision_request r ON r.id = a.request_id"
        " WHERE r.group_key = ? AND a.choice != 'other' GROUP BY a.choice ORDER BY COUNT(*) DESC LIMIT 1",
        (group_key,),
    ).fetchone()
    return str(row[0]) if row else None


def preview_rule(conn: sqlite3.Connection, rule: UserRule) -> dict[str, Any]:
    """편집 중 규칙의 조건 일치만 센다. 내용은 저장하거나 로그에 남기지 않는다."""
    t = Triager(conn, None)
    count = 0
    items: list[dict[str, Any]] = []
    for mail in conn.execute(
        "SELECT m.* FROM mail m JOIN mail_body b ON b.mail_id=m.id WHERE m.is_restored=0"
        " ORDER BY COALESCE(m.sent_at,'') DESC,m.id DESC"
    ):
        if matches(rule, t._facts(mail)):
            count += 1
            if len(items) < 20:
                items.append(
                    {k: mail[k] for k in ("id", "sent_at", "sender_name", "sender_address", "subject")}
                )
    return {"count": count, "items": items}


def preview_apply(conn: sqlite3.Connection, config: ConfigStore | None = None) -> dict[str, int]:
    """현재 사실 기준 예상치. 실행 중 새 재사용 원천이 생기면 호출 수는 줄 수 있다."""
    t = Triager(conn, None)
    t._user_rules = load_rules(config or default_config_store())
    count = llm = protected = 0
    for mail in conn.execute(
        "SELECT m.*,s.source FROM mail m JOIN mail_body b ON b.mail_id=m.id"
        " JOIN mail_status s ON s.mail_id=m.id WHERE m.is_restored=0"
    ):
        count += 1
        if mail["source"] in ("user", "decision"):
            protected += 1
        elif (
            t._automatic_decision(mail, t._thread_of(mail["id"]), t._facts(mail)) is None
            and t._historical_llm_decision(mail["id"]) is None
            and t._reuse_llm(mail) is None
        ):
            llm += 1
    return {"count": count, "llm_count": llm, "protected_count": protected}


# --- 작업 ---------------------------------------------------------------------------------------
REAPPLY_SCOPE = (
    " FROM mail m JOIN mail_body b ON b.mail_id=m.id WHERE m.is_restored=0 AND m.id<=?"
    " AND (? IS NULL OR (COALESCE(m.sent_at,'') < ?"
    " OR (COALESCE(m.sent_at,'') = ? AND m.id < ?)))"
)


def triage_pending() -> tuple[str, tuple[Any, ...]]:
    predicate, args = unfinished(TRIAGE, {MAIL_NORMALIZED})
    # 이전 버전의 판정도 구독 커서까지 소비한 정규화 입력이면 끝난 것으로 인정한다.
    # 새 정규화 사건은 기존 결과가 있어도 다시 판정한다.
    return (
        "((" + predicate + ") OR NOT EXISTS (SELECT 1 FROM mail_status ms"  # noqa: S608
        " WHERE ms.mail_id=m.id AND ms.state IS NOT NULL))"
        " AND (EXISTS (SELECT 1 FROM job_mail_done d WHERE d.stage=? AND d.mail_id=m.id)"
        " OR NOT EXISTS (SELECT 1 FROM triage_result t WHERE t.mail_id=m.id)"
        " OR EXISTS (SELECT 1 FROM event_mail_revision r WHERE r.mail_id=m.id AND r.type=?"
        " AND r.event_id>COALESCE((SELECT last_event_id FROM event_cursor WHERE subscriber=?),0)))",
        (*args, TRIAGE, MAIL_NORMALIZED, SUBSCRIBER),
    )


class TriageJob:
    """`mail.normalized`를 받아 판정한다. 메일 한 통마다 판정과 진행 위치를 한 트랜잭션에 저장한다.

    LLM 호출은 쓰기 트랜잭션 밖(`prepare_batch`)에서 하고 저장 때 응답과 실행 기록만 쓴다. 호출을 기다리는
    동안 멈춤 요청을 확인하고, 요청 뒤 `stop_grace`초 안에 끝나지 않으면 응답을 버린 채 멈춘다(그 메일은
    쓰지 않으며 실패로 세지 않고, 재개하면 그 메일부터 다시 한다).
    """

    kind = TRIAGE

    def __init__(
        self,
        classify: Classifier | None,
        batch_size: int = 20,
        *,
        config: ConfigStore | None = None,
        stop_grace: float = STOP_GRACE_SECONDS,
        parallel: Callable[[], int] | None = None,
    ) -> None:
        self.config = config or default_config_store()
        self.classify = classify
        # 사내·외부 API면 다음 메일 N통의 호출을 미리 동시에 시작한다(등재 설계 "외부 API 동시 판정").
        self.parallel = parallel or (lambda: 1)
        self._ahead: dict[int, tuple[MailFacts, Future[SaveReply]]] = {}
        self._pool: ThreadPoolExecutor | None = None
        # 사건 경로에서 한 번에 훑는 사건 수. 판정·저장은 늘 메일 한 통씩 한다.
        self.batch_size = batch_size
        self.stop_grace = stop_grace
        self._triager: Triager | None = None

    def finish(self) -> None:
        self._triager = None
        # 미리 시작한 호출은 기다리지 않고 버린다. 그 메일은 쓰지 않았으므로 다음 실행이 다시 부른다.
        self._ahead.clear()
        if self._pool is not None:
            self._pool.shutdown(wait=False, cancel_futures=True)
            self._pool = None

    def _lanes(self) -> int:
        if not isinstance(self.classify, GatewayClassifier):
            return 1
        lanes = max(1, min(16, int(self.parallel())))
        if lanes > 1 and load_stage(self.config, LLM_STAGE).endpoint == "ollama":
            return 1
        return lanes

    def _upcoming(self, ctx: BatchContext, lanes: int) -> list[int] | None:
        """run_batch가 차례로 판정할 다음 메일들. 미리 부를 수 없는 경로(재시도·다시 적용)면 None."""
        if ctx.params.get("retry_failed") or ctx.params.get("reapply"):
            return None
        if "mail_ids" in ctx.params:
            return unfinished_ids(ctx.conn, triage_pending(), ctx.params["mail_ids"], lanes)
        # 앱은 사건을 한 개씩 훑는다(batch_size=1). 미리 볼 때는 칸 수의 두 배까지 본다.
        page = fetch(ctx.conn, SUBSCRIBER, {MAIL_NORMALIZED}, limit=max(self.batch_size, lanes * 2))
        found = [
            mid for mid in (int(e.payload["mail_id"]) for e in page.events) if self._wanted(ctx.conn, mid)
        ]
        return list(dict.fromkeys(found))[:lanes]

    def _prepare_ahead(self, ctx: BatchContext, t: Triager, upcoming: list[int], lanes: int) -> None:
        if self.classify is None:
            return
        if self._pool is None:
            self._pool = ThreadPoolExecutor(max_workers=16, thread_name_prefix="mailmgr-triage")
        for mid in list(self._ahead):
            if mid not in upcoming:
                self._ahead.pop(mid)
        for mid in upcoming:
            if mid in self._ahead:
                continue
            facts = t.pending_llm(mid)
            if facts is not None:
                self._ahead[mid] = (facts, self._pool.submit(_begin(self.classify, facts, ctx.conn)))
        head = upcoming[0]
        ready = self._ahead.pop(head, None)
        if ready is None:
            return
        facts, future = ready
        t.prepared[head] = (facts, call_with_stop(future.result, ctx.stop_requested, grace=self.stop_grace))

    def _handler(self, conn: sqlite3.Connection) -> Triager:
        # 사용자 주소의 원천인 수집 표는 이 작업 동안 바뀌지 않는다. 소유자 주소를
        # 묶음마다 전체 메일·사본에서 다시 구하면 메일 수의 제곱으로 느려진다.
        if self._triager is None:
            self._triager = Triager(conn, self.classify, self.config)
        self._triager.conn = conn
        self._triager._user_rules = load_rules(self.config)
        return self._triager

    def prepare_batch(self, ctx: BatchContext, cursor: Any | None) -> None:
        """다음 메일이 LLM 판정이 필요한지 읽기 연결에서 보고, 필요하면 트랜잭션 밖에서 미리 부른다."""
        t = self._handler(ctx.conn)
        t.prepared.clear()
        if self.classify is None:
            return
        lanes = self._lanes()
        if lanes > 1 and (upcoming := self._upcoming(ctx, lanes)) is not None:
            if upcoming:
                self._prepare_ahead(ctx, t, upcoming, lanes)
            return
        picked = self._pick(ctx, cursor)
        if picked is None:
            return
        mid, reapply = picked
        facts = t.pending_llm(mid, reapply=reapply)
        if facts is None:
            return
        work = _begin(self.classify, facts, ctx.conn)
        t.prepared[mid] = (facts, call_with_stop(work, ctx.stop_requested, grace=self.stop_grace))

    def _pick(self, ctx: BatchContext, cursor: Any | None) -> tuple[int, bool] | None:
        """run_batch가 이번에 판정할 메일과 reapply 여부. 두 단계가 같은 규칙으로 고른다."""
        if "mail_ids" in ctx.params and not ctx.params.get("retry_failed"):
            ids = unfinished_ids(ctx.conn, triage_pending(), ctx.params["mail_ids"], 1)
            return (ids[0], False) if ids else None
        if ctx.params.get("retry_failed"):
            refs = ctx.failed_items("triage", str(cursor or ""), 1)
            return (int(refs[0].split(":")[1]), bool(ctx.params.get("reapply"))) if refs else None
        if ctx.params.get("reapply"):
            rows = self._reapply_rows(ctx.conn, self._reapply_progress(ctx.conn, cursor))
            return (int(rows[0]["id"]), True) if rows else None
        mid, _, _ = self._next_event(ctx.conn)
        return (mid, False) if mid is not None else None

    def run_batch(self, ctx: BatchContext, cursor: Any | None) -> BatchResult:
        t = self._handler(ctx.conn)
        try:
            return self._run_one(ctx, cursor, t)
        finally:
            t.prepared.clear()

    def _run_one(self, ctx: BatchContext, cursor: Any | None, t: Triager) -> BatchResult:
        if "mail_ids" in ctx.params and not ctx.params.get("retry_failed"):
            ids = ctx.params["mail_ids"]
            targets = unfinished_ids(ctx.conn, triage_pending(), ids, 1)
            for mid in targets:
                _triage_item(ctx, t, f"mail:{mid}", mid)
            mark_done(ctx.conn, TRIAGE, targets, {MAIL_NORMALIZED})
            remaining = len(unfinished_ids(ctx.conn, triage_pending(), ids))
            return BatchResult(None, len(targets), remaining == 0, remaining=remaining)
        if ctx.params.get("retry_failed"):
            refs = ctx.failed_items("triage", str(cursor or ""), 1)
            for ref in refs:
                _triage_item(ctx, t, ref, int(ref.split(":")[1]), bool(ctx.params.get("reapply")))
            after = refs[-1] if refs else str(cursor or "")
            return BatchResult(after, len(refs), not refs, remaining=ctx.failed_count("triage", after))
        if ctx.params.get("reapply"):
            progress = self._reapply_progress(ctx.conn, cursor)
            rows = self._reapply_rows(ctx.conn, progress)
            for row in rows:
                _triage_item(ctx, t, f"mail:{row['id']}", int(row["id"]), True)
            if rows:
                progress["after"] = [rows[-1]["sent"], rows[-1]["id"]]
            remaining = int(
                ctx.conn.execute("SELECT COUNT(*)" + REAPPLY_SCOPE, self._reapply_args(progress)).fetchone()[
                    0
                ]
            )
            return BatchResult(progress, len(rows), not rows, remaining=remaining)
        before = cursor_of(ctx.conn, SUBSCRIBER)
        target, upto, consumed = self._next_event(ctx.conn)
        if target is not None:
            _triage_item(ctx, t, f"mail:{target}", target)
            mark_done(ctx.conn, TRIAGE, [target], {MAIL_NORMALIZED})
        if upto:
            advance(ctx.conn, SUBSCRIBER, upto)
        return BatchResult(
            cursor=upto,
            processed=consumed,
            done=target is None and upto <= before,
            remaining=pending_count(ctx.conn, SUBSCRIBER, {MAIL_NORMALIZED}),
        )

    def _next_event(self, conn: sqlite3.Connection) -> tuple[int | None, int, int]:
        """(판정할 메일 또는 None, 커서를 옮길 사건 번호, 그때까지 소비한 구독 사건 수)."""
        page = fetch(conn, SUBSCRIBER, {MAIL_NORMALIZED}, limit=self.batch_size)
        for consumed, e in enumerate(page.events, 1):
            mid = int(e.payload["mail_id"])
            if self._wanted(conn, mid):
                return mid, e.id, consumed
        return None, page.scanned_to, len(page.events)

    @staticmethod
    def _wanted(conn: sqlite3.Connection, mid: int) -> bool:
        """사건 경로에서 판정할 메일인지. 정상 사건 경로는 앞선 LLM 실패 기본값을 다시 시도할 수 있다.

        물결은 같은 실패를 끝없이 고르지 않고 명시적 재시도에 남긴다.
        """
        if unfinished_ids(conn, triage_pending(), [mid]):
            return True
        latest = conn.execute(
            "SELECT rule_id FROM triage_result WHERE mail_id=? ORDER BY id DESC LIMIT 1", (mid,)
        ).fetchone()
        return latest is not None and latest[0] == "llm_failed"

    @staticmethod
    def _reapply_progress(conn: sqlite3.Connection, cursor: Any | None) -> dict[str, Any]:
        if cursor:
            return dict(cursor)
        return {"max_id": conn.execute("SELECT COALESCE(MAX(id),0) FROM mail").fetchone()[0]}

    def _reapply_rows(self, conn: sqlite3.Connection, progress: dict[str, Any]) -> list[sqlite3.Row]:
        return conn.execute(
            "SELECT m.id,COALESCE(m.sent_at,'') AS sent"
            + REAPPLY_SCOPE
            + " ORDER BY COALESCE(m.sent_at,'') DESC,m.id DESC LIMIT 1",
            self._reapply_args(progress),
        ).fetchall()

    @staticmethod
    def _reapply_args(progress: dict[str, Any]) -> tuple[Any, ...]:
        after = progress.get("after")
        return (
            progress["max_id"],
            *(after[0] if after else None for _ in range(3)),
            after[1] if after else None,
        )


def _triage_item(ctx: BatchContext, t: Triager, ref: str, mail_id: int, reapply: bool = False) -> None:
    if ctx.isolate("triage", ref, partial(_triage, t, mail_id, reapply)) is None:
        record_failure_default(ctx.conn, mail_id)


def _triage(t: Triager, mail_id: int, reapply: bool = False) -> bool:
    t.triage(mail_id, reapply=reapply)
    return True


def record_failure_default(conn: sqlite3.Connection, mail_id: int) -> None:
    """판정이 실패한 메일(LLM 오류 등): 아직 판정이 없으면 등재로 둔다.

    다음 정규화 이벤트 때 다시 판정한다.
    """
    if conn.execute("SELECT 1 FROM triage_result WHERE mail_id = ?", (mail_id,)).fetchone() is not None:
        return
    with publishing_changes(conn, [mail_id]):
        conn.execute(
            "INSERT INTO triage_result (mail_id, state, decided_by, rule_id, decided_at)"
            " VALUES (?, 'indexed', 'default', 'llm_failed', ?)",
            (mail_id, now_utc()),
        )
