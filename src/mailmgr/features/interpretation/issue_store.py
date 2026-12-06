"""이슈 단위 스레드 카드 저장소(읽기·쓰기·부분 지문·진행 수)."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from mailmgr.core.store import now_utc
from mailmgr.features.interpretation.domain.issue_card import (
    ISSUE_FORMAT,
    Evidence,
    History,
    Issue,
    IssueCard,
    IssueItem,
    thread_state,
)
from mailmgr.features.interpretation.domain.issue_input import Reflected
from mailmgr.features.interpretation.domain.thread_card import Line, Member
from mailmgr.features.interpretation.thread_cards import ThreadInput, body_hash


@dataclass(frozen=True)
class StoredCard:
    card: IssueCard
    method: str | None
    input_hash: str | None
    format: int
    truncated: bool


def load_card(conn: sqlite3.Connection, thread_id: int, members: Sequence[Member]) -> StoredCard | None:
    """저장된 이슈 카드를 읽어 mail_id를 카드 입력 번호(n)로 바꾼다. 근거 메일이 없으면 None."""
    row = conn.execute(
        "SELECT summary,method,input_hash,format,truncated,status FROM thread_card WHERE thread_id=?",
        (thread_id,),
    ).fetchone()
    if row is None or row["status"] != "done":
        return None
    by_mail_id = {m.mail_id: m.n for m in members}

    history_rows = conn.execute(
        "SELECT issue_no,seq,status,reason,mail_id,quote,at FROM thread_card_issue_history"
        " WHERE thread_id=? ORDER BY issue_no,seq",
        (thread_id,),
    ).fetchall()
    histories: dict[int, list[History]] = {}
    for h in history_rows:
        mid = int(h["mail_id"])
        if mid not in by_mail_id:
            return None
        histories.setdefault(int(h["issue_no"]), []).append(
            History(
                status=str(h["status"]),
                reason=str(h["reason"]),
                evidence=Evidence(by_mail_id[mid], str(h["quote"])),
                at=str(h["at"]),
            )
        )

    item_rows = conn.execute(
        "SELECT issue_no,item_no,kind,text,mail_id,quote,owner,due,direction,"
        "item_state,state_mail_id,state_quote,replaces_issue_no,replaces_item_no"
        " FROM thread_card_issue_item WHERE thread_id=? ORDER BY issue_no,item_no",
        (thread_id,),
    ).fetchall()
    items_by_issue: dict[int, list[IssueItem]] = {}
    for it in item_rows:
        mid = int(it["mail_id"])
        if mid not in by_mail_id:
            return None
        state_ev: Evidence | None = None
        if it["state_mail_id"] is not None:
            smid = int(it["state_mail_id"])
            if smid not in by_mail_id:
                return None
            state_ev = Evidence(by_mail_id[smid], str(it["state_quote"]))
        replaces: tuple[int, int] | None = None
        if it["replaces_issue_no"] is not None and it["replaces_item_no"] is not None:
            replaces = (int(it["replaces_issue_no"]), int(it["replaces_item_no"]))
        items_by_issue.setdefault(int(it["issue_no"]), []).append(
            IssueItem(
                no=int(it["item_no"]),
                kind=str(it["kind"]),
                text=str(it["text"]),
                evidence=Evidence(by_mail_id[mid], str(it["quote"])),
                owner=str(it["owner"]),
                due=str(it["due"]),
                direction=str(it["direction"]),
                state=str(it["item_state"]),
                state_evidence=state_ev,
                replaces=replaces,
            )
        )

    issue_rows = conn.execute(
        "SELECT no,title,status,judgment,mail_id,quote,opened_mail_id FROM thread_card_issue"
        " WHERE thread_id=? ORDER BY no",
        (thread_id,),
    ).fetchall()
    issues: list[Issue] = []
    for ir in issue_rows:
        mid = int(ir["mail_id"])
        omid = int(ir["opened_mail_id"])
        if mid not in by_mail_id or omid not in by_mail_id:
            return None
        no = int(ir["no"])
        issues.append(
            Issue(
                no=no,
                title=str(ir["title"]),
                status=str(ir["status"]),
                judgment=str(ir["judgment"]),
                evidence=Evidence(by_mail_id[mid], str(ir["quote"])),
                opened_n=by_mail_id[omid],
                history=tuple(histories.get(no, ())),
                items=tuple(items_by_issue.get(no, ())),
            )
        )

    link_rows = conn.execute(
        "SELECT a,b FROM thread_card_issue_link WHERE thread_id=? ORDER BY a,b",
        (thread_id,),
    ).fetchall()
    links = frozenset((int(lr["a"]), int(lr["b"])) for lr in link_rows)
    card = IssueCard(str(row["summary"]), tuple(issues), links)
    return StoredCard(
        card=card,
        method=str(row["method"]) if row["method"] is not None else None,
        input_hash=str(row["input_hash"]) if row["input_hash"] is not None else None,
        format=int(row["format"]),
        truncated=bool(row["truncated"]),
    )


def reflected(conn: sqlite3.Connection, thread_id: int) -> dict[int, Reflected]:
    """한 줄이 채워진 thread_card_mail 행만 반영된 메일로 돌려준다."""
    return {
        int(row["mail_id"]): Reflected(
            mail_id=int(row["mail_id"]),
            body_hash=str(row["body_hash"]),
            file_hash=str(row["file_hash"]),
        )
        for row in conn.execute(
            "SELECT mail_id,body_hash,file_hash FROM thread_card_mail WHERE thread_id=? AND line<>''",
            (thread_id,),
        )
    }


def reflected_lines(
    conn: sqlite3.Connection, thread_id: int, members: Sequence[Member]
) -> tuple[tuple[int, str, str], ...]:
    """반영된 메일의 (n, 날짜·보낸사람·역할, 한 줄) 목록을 번호순으로 돌려준다."""
    by_id = {m.mail_id: m for m in members}
    rows: list[tuple[int, str, str]] = []
    for r in conn.execute(
        "SELECT mail_id,line,role FROM thread_card_mail WHERE thread_id=? AND line<>''",
        (thread_id,),
    ):
        mid = int(r["mail_id"])
        member = by_id.get(mid)
        if member is None:
            continue
        meta = f"{member.when} {member.sender} · {r['role']}"
        rows.append((member.n, meta, str(r["line"])))
    rows.sort(key=lambda item: item[0])
    return tuple(rows)


def issue_fingerprint(parts: Sequence[tuple[int, str, Sequence[Mapping[str, Any]]]]) -> str:
    """기존 fingerprint와 같은 직렬화로 앞머리만 ISSUE_FORMAT(2)을 써서 지문을 만든다."""
    normalized = [[mid, source, [dict(rd) for rd in readings]] for mid, source, readings in parts]
    payload = json.dumps(
        [ISSUE_FORMAT, normalized], ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def partial_hash(value: ThreadInput, upto_n: int) -> str:
    """n <= upto_n 구성원까지의 부분 입력 지문."""
    included = [part for member, part in zip(value.members, value.parts, strict=True) if member.n <= upto_n]
    return issue_fingerprint(included)


def save_card(
    conn: sqlite3.Connection,
    value: ThreadInput,
    card: IssueCard,
    lines: Sequence[Line],
    upto_n: int,
    *,
    model: str | None,
    run_id: int | None,
    truncated: bool,
    dropped: int,
) -> None:
    """이슈 카드와 반영 메일 한 줄을 저장한다. 본문 지문이 같은 기존 한 줄은 고정한다."""
    upto_members = [m for m in value.members if m.n <= upto_n]
    numbers = {m.n: m.mail_id for m in value.members}
    old_card = conn.execute(
        "SELECT format,truncated FROM thread_card WHERE thread_id=?", (value.thread_id,)
    ).fetchone()
    prev_truncated = (
        bool(old_card["truncated"]) if old_card is not None and int(old_card["format"]) >= 2 else False
    )

    old_mails = {
        int(r["mail_id"]): r
        for r in conn.execute("SELECT * FROM thread_card_mail WHERE thread_id=?", (value.thread_id,))
    }
    new_lines = {line.n: line for line in lines}
    mail_rows: list[tuple[int, int, str, str, str, str]] = []
    for m in upto_members:
        bh = body_hash(m.source)
        prev = old_mails.get(m.mail_id)
        if prev is not None and prev["body_hash"] == bh and prev["line"]:
            line_text, role = str(prev["line"]), str(prev["role"])
        elif m.n in new_lines:
            line_text, role = new_lines[m.n].line, new_lines[m.n].role
        else:
            line_text, role = "", "other"
        mail_rows.append((value.thread_id, m.mail_id, line_text, role, bh, m.file_hash))

    reflected_count = sum(1 for row in mail_rows if row[2])
    now = now_utc()
    conn.execute(
        "INSERT INTO thread_card(thread_id,status,method,summary,detail,detail_hash,state,"
        "state_mail_id,state_quote,input_hash,failed_hash,format,mail_count,truncated,dropped,"
        "model,ai_run_id,created_at)"
        " VALUES (?,'done','llm',?,'','',?,NULL,'',?,NULL,?,?,?,?,?,?,?)"
        " ON CONFLICT(thread_id) DO UPDATE SET"
        " status='done',method='llm',summary=excluded.summary,detail='',detail_hash='',"
        " state=excluded.state,state_mail_id=NULL,state_quote='',"
        " input_hash=excluded.input_hash,failed_hash=NULL,format=excluded.format,"
        " mail_count=excluded.mail_count,truncated=excluded.truncated,dropped=excluded.dropped,"
        " model=excluded.model,ai_run_id=excluded.ai_run_id,created_at=excluded.created_at",
        (
            value.thread_id,
            card.summary,
            thread_state(card),
            partial_hash(value, upto_n),
            ISSUE_FORMAT,
            reflected_count,
            int(prev_truncated or truncated),
            dropped,
            model,
            run_id,
            now,
        ),
    )
    conn.execute("DELETE FROM thread_card_mail WHERE thread_id=?", (value.thread_id,))
    conn.execute("DELETE FROM thread_card_item WHERE thread_id=?", (value.thread_id,))
    conn.execute("DELETE FROM thread_card_issue WHERE thread_id=?", (value.thread_id,))

    conn.executemany(
        "INSERT INTO thread_card_mail(thread_id,mail_id,line,role,body_hash,file_hash) VALUES (?,?,?,?,?,?)",
        mail_rows,
    )
    for issue in card.issues:
        updated_at = issue.history[-1].at if issue.history else now
        conn.execute(
            "INSERT INTO thread_card_issue(thread_id,no,title,status,judgment,mail_id,quote,"
            "opened_mail_id,updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (
                value.thread_id,
                issue.no,
                issue.title,
                issue.status,
                issue.judgment,
                numbers[issue.evidence.n],
                issue.evidence.quote,
                numbers[issue.opened_n],
                updated_at,
            ),
        )
        conn.executemany(
            "INSERT INTO thread_card_issue_history(thread_id,issue_no,seq,status,reason,mail_id,quote,at)"
            " VALUES (?,?,?,?,?,?,?,?)",
            [
                (
                    value.thread_id,
                    issue.no,
                    seq,
                    h.status,
                    h.reason,
                    numbers[h.evidence.n],
                    h.evidence.quote,
                    h.at,
                )
                for seq, h in enumerate(issue.history, 1)
            ],
        )
        conn.executemany(
            "INSERT INTO thread_card_issue_item(thread_id,issue_no,item_no,kind,text,mail_id,quote,"
            "owner,due,direction,item_state,state_mail_id,state_quote,replaces_issue_no,replaces_item_no)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    value.thread_id,
                    issue.no,
                    item.no,
                    item.kind,
                    item.text,
                    numbers[item.evidence.n],
                    item.evidence.quote,
                    item.owner,
                    item.due,
                    item.direction,
                    item.state,
                    numbers[item.state_evidence.n] if item.state_evidence is not None else None,
                    item.state_evidence.quote if item.state_evidence is not None else "",
                    item.replaces[0] if item.replaces is not None else None,
                    item.replaces[1] if item.replaces is not None else None,
                )
                for item in issue.items
            ],
        )
    conn.executemany(
        "INSERT INTO thread_card_issue_link(thread_id,a,b) VALUES (?,?,?)",
        [(value.thread_id, a, b) for a, b in sorted(card.links)],
    )


def clear_card(conn: sqlite3.Connection, thread_id: int) -> None:
    """스레드 카드와 연쇄된 이슈·한 줄 표를 모두 지운다."""
    conn.execute("DELETE FROM thread_card WHERE thread_id=?", (thread_id,))


def save_failure(
    conn: sqlite3.Connection, value: ThreadInput, *, model: str | None, run_id: int | None
) -> None:
    """실패 지문(전체)을 기록한다. 기존 카드가 있으면 유지하고, 첫 카드면 삭제 트리거용 빈 행을 둔다."""
    conn.execute(
        "INSERT INTO thread_card(thread_id,status,method,input_hash,failed_hash,format,mail_count,"
        "model,ai_run_id,created_at) VALUES (?,'failed','llm','',?,?,0,?,?,?)"
        " ON CONFLICT(thread_id) DO UPDATE SET failed_hash=excluded.failed_hash",
        (
            value.thread_id,
            value.input_hash,
            ISSUE_FORMAT,
            model,
            run_id,
            now_utc(),
        ),
    )
    row = conn.execute("SELECT status FROM thread_card WHERE thread_id=?", (value.thread_id,)).fetchone()
    if row is not None and row["status"] == "failed":
        conn.executemany(
            "INSERT OR REPLACE INTO thread_card_mail(thread_id,mail_id,line,role,body_hash,file_hash)"
            " VALUES (?,?,'','other',?,?)",
            [(value.thread_id, m.mail_id, body_hash(m.source), m.file_hash) for m in value.members],
        )


def progress(conn: sqlite3.Connection, thread_id: int, value: ThreadInput) -> tuple[int, int]:
    """(반영 수, 등재 구성원 수)."""
    member_ids = {m.mail_id for m in value.members}
    ref_ids = set(reflected(conn, thread_id)) & member_ids
    return len(ref_ids), len(value.members)
