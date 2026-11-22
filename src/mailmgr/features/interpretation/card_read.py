"""스레드 카드 탭에 제공하는 카드 표 읽기."""

import sqlite3


def has_card_tables(conn: sqlite3.Connection) -> bool:
    row = conn.execute(
        "SELECT COUNT(*) FROM sqlite_schema WHERE type='table' AND "
        "name IN ('thread_card','thread_card_mail','thread_card_item')"
    ).fetchone()
    return int(row[0]) == 3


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
