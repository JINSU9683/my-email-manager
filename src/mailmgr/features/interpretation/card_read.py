"""스레드 카드 탭에 제공하는 카드 표 읽기."""

import re
import sqlite3

_EVIDENCE_ISSUE = re.compile(r"^I([1-9]\d*)$")
_EVIDENCE_ITEM = re.compile(r"^I([1-9]\d*)-([1-9]\d*)$")
_EVIDENCE_ITEM_STATE = re.compile(r"^I([1-9]\d*)-([1-9]\d*)s$")
_EVIDENCE_HISTORY = re.compile(r"^I([1-9]\d*)h([1-9]\d*)$")


def has_card_tables(conn: sqlite3.Connection) -> bool:
    row = conn.execute(
        "SELECT COUNT(*) FROM sqlite_schema WHERE type='table' AND "
        "name IN ('thread_card','thread_card_mail','thread_card_item')"
    ).fetchone()
    return int(row[0]) == 3


def has_issue_tables(conn: sqlite3.Connection) -> bool:
    row = conn.execute(
        "SELECT COUNT(*) FROM sqlite_schema WHERE type='table' AND "
        "name IN ('thread_card_issue','thread_card_issue_history',"
        "'thread_card_issue_item','thread_card_issue_link')"
    ).fetchone()
    return int(row[0]) == 4


def card_candidates(
    conn: sqlite3.Connection,
    target: str,
    threads: str,
    favorites: str,
    *,
    q: str,
    states: tuple[str, ...],
    failed: bool,
    favorites_first: bool,
    open_first: bool,
    after: tuple[int, str, int] | None,
    limit: int,
) -> list[sqlite3.Row]:
    filters = []
    args: list[str | int] = [favorites_first, open_first]
    if q:
        filters.append("(instr(lower(t.subject),lower(?))>0 OR instr(lower(c.summary),lower(?))>0)")
        args.extend((q, q))
    if states:
        filters.append("c.state IN (" + ",".join("?" for _ in states) + ")")
        args.extend(states)
    if failed:
        filters.append("c.status='failed'")
    where = " WHERE " + " AND ".join(filters) if filters else ""
    boundary = " HAVING (priority,MAX(m.time),c.thread_id)<(?,?,?)" if after is not None else ""
    if after is not None:
        args.extend(after)
    return conn.execute(
        "WITH target AS NOT MATERIALIZED (" + target + ") "  # noqa: S608 - 조립 계층의 내부 SQL만 연결
        "SELECT c.thread_id,t.subject,c.status,c.state,c.summary,"
        " (f.thread_id IS NOT NULL) AS favorite,"
        " 2*(? AND f.thread_id IS NOT NULL)+(? AND c.state='open') AS priority,"
        " MAX(m.time) AS last_at,COUNT(*) AS mail_count"
        " FROM target m JOIN thread_card c ON c.thread_id=m.thread_id"
        " JOIN (" + threads + ") t ON t.id=c.thread_id"
        " LEFT JOIN ("
        + favorites
        + ") f ON f.thread_id=c.thread_id"
        + where
        + " GROUP BY c.thread_id"
        + boundary
        + " ORDER BY priority DESC,last_at DESC,c.thread_id DESC LIMIT ?",
        (*args, limit),
    ).fetchall()


def has_target_cards(conn: sqlite3.Connection, target: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM thread_card c JOIN (" + target + ") m ON m.thread_id=c.thread_id LIMIT 1"  # noqa: S608
        ).fetchone()
        is not None
    )


def card_item_counts(conn: sqlite3.Connection, target: str, thread_id: int) -> dict[str, int]:
    return dict(
        conn.execute(
            "WITH target AS NOT MATERIALIZED (" + target + ") "  # noqa: S608
            "SELECT i.kind,COUNT(*) FROM thread_card_item i JOIN target m"
            " ON m.id=i.mail_id AND m.thread_id=i.thread_id WHERE i.thread_id=? GROUP BY i.kind",
            (thread_id,),
        ).fetchall()
    )


def card_header(conn: sqlite3.Connection, threads: str, thread_id: int) -> sqlite3.Row | None:
    row: sqlite3.Row | None = conn.execute(
        "SELECT c.*,t.subject FROM thread_card c JOIN (" + threads + ") t"  # noqa: S608
        " ON t.id=c.thread_id WHERE c.thread_id=?",
        (thread_id,),
    ).fetchone()
    return row


def card_mails(conn: sqlite3.Connection, thread_id: int) -> dict[int, tuple[str, str]]:
    return {
        mid: (role, line)
        for mid, role, line in conn.execute(
            "SELECT mail_id,role,line FROM thread_card_mail WHERE thread_id=?", (thread_id,)
        )
    }


def card_items(conn: sqlite3.Connection, thread_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT kind,text,owner,due,item_state,mail_id,quote FROM thread_card_item"
        " WHERE thread_id=? ORDER BY seq",
        (thread_id,),
    ).fetchall()


def card_issues(
    conn: sqlite3.Connection, thread_id: int
) -> tuple[list[sqlite3.Row], list[sqlite3.Row], list[sqlite3.Row], list[sqlite3.Row]]:
    if not has_issue_tables(conn):
        return [], [], [], []
    issues = conn.execute(
        "SELECT no,title,status,judgment,mail_id FROM thread_card_issue WHERE thread_id=? ORDER BY no",
        (thread_id,),
    ).fetchall()
    histories = conn.execute(
        "SELECT issue_no,seq,status,reason,mail_id,at FROM thread_card_issue_history"
        " WHERE thread_id=? ORDER BY issue_no,seq",
        (thread_id,),
    ).fetchall()
    items = conn.execute(
        "SELECT issue_no,item_no,kind,text,mail_id,owner,due,direction,item_state,"
        "replaces_issue_no,replaces_item_no FROM thread_card_issue_item"
        " WHERE thread_id=? ORDER BY issue_no,item_no",
        (thread_id,),
    ).fetchall()
    links = conn.execute(
        "SELECT a,b FROM thread_card_issue_link WHERE thread_id=? ORDER BY a,b",
        (thread_id,),
    ).fetchall()
    return issues, histories, items, links


def card_evidence_row(conn: sqlite3.Connection, thread_id: int, ref: str) -> tuple[int, str] | None:
    """카드 안 식별자(I{n}, I{n}-{m}, I{n}-{m}s, I{n}h{k})의 (mail_id, quote)를 돌려준다."""
    if not has_issue_tables(conn):
        return None
    if m := _EVIDENCE_ISSUE.fullmatch(ref):
        row = conn.execute(
            "SELECT mail_id,quote FROM thread_card_issue WHERE thread_id=? AND no=?",
            (thread_id, int(m.group(1))),
        ).fetchone()
    elif m := _EVIDENCE_ITEM.fullmatch(ref):
        row = conn.execute(
            "SELECT mail_id,quote FROM thread_card_issue_item WHERE thread_id=? AND issue_no=? AND item_no=?",
            (thread_id, int(m.group(1)), int(m.group(2))),
        ).fetchone()
    elif m := _EVIDENCE_ITEM_STATE.fullmatch(ref):
        row = conn.execute(
            "SELECT state_mail_id AS mail_id,state_quote AS quote FROM thread_card_issue_item"
            " WHERE thread_id=? AND issue_no=? AND item_no=? AND state_mail_id IS NOT NULL",
            (thread_id, int(m.group(1)), int(m.group(2))),
        ).fetchone()
    elif m := _EVIDENCE_HISTORY.fullmatch(ref):
        row = conn.execute(
            "SELECT mail_id,quote FROM thread_card_issue_history WHERE thread_id=? AND issue_no=? AND seq=?",
            (thread_id, int(m.group(1)), int(m.group(2))),
        ).fetchone()
    else:
        return None
    if row is None or not row["quote"]:
        return None
    return int(row["mail_id"]), str(row["quote"])
