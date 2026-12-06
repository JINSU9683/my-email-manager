"""대상 메일과 해석 결과를 스레드 카드 탭의 읽기 모델로 조립한다."""

import sqlite3
from collections import Counter
from collections.abc import Callable

from mailmgr.app.mailbox import mailbox_target
from mailmgr.core.markdown.excerpt import excerpt_context
from mailmgr.core.store import Store
from mailmgr.features.ingestion.mailbox import mailbox_participants, mailbox_threads
from mailmgr.features.ingestion.merge import representative as resolve_thread
from mailmgr.features.interpretation.card_read import (
    card_candidates,
    card_evidence_row,
    card_header,
    card_issues,
    card_item_counts,
    card_items,
    card_mails,
    has_card_tables,
    has_target_cards,
)
from mailmgr.features.triage.service import current_state
from mailmgr.features.viewer.cards import (
    CardCounts,
    CardCursor,
    CardDetail,
    CardFilter,
    CardHistory,
    CardIssue,
    CardIssueItem,
    CardItem,
    CardLine,
    CardMail,
    CardPage,
    CardQueryPort,
    CardSort,
    CardState,
    EvidenceContext,
)

FAVORITES = "SELECT thread_id FROM thread_card_favorite"


class CardQuery:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        self.target = mailbox_target()
        self.threads = mailbox_threads()

    def page(self, filters: CardFilter, cursor: CardCursor | None, limit: int = 50) -> CardPage:
        if not has_card_tables(self.conn):
            return CardPage((), None, False)
        rows = card_candidates(
            self.conn,
            self.target,
            self.threads,
            FAVORITES,
            q=filters.q,
            states=filters.states,
            failed=filters.failed,
            favorites_first=filters.sort != CardSort.TIMELINE,
            open_first=filters.sort == CardSort.OPEN,
            after=(cursor.priority, cursor.time, cursor.id) if cursor else None,
            limit=limit + 1,
        )
        items = tuple(
            CardLine(
                row["thread_id"],
                row["subject"],
                row["last_at"],
                row["mail_count"],
                row["status"],
                CardState(row["state"]),
                row["summary"],
                CardCounts(**card_item_counts(self.conn, self.target, row["thread_id"])),
                bool(row["favorite"]),
            )
            for row in rows[:limit]
        )
        next_cursor = (
            CardCursor(items[-1].last_at, items[-1].thread_id, rows[limit - 1]["priority"]).encode()
            if len(rows) > limit
            else None
        )
        return CardPage(items, next_cursor, bool(items) or has_target_cards(self.conn, self.target))

    def detail(self, thread_id: int) -> CardDetail | None:
        thread_id = resolve_thread(self.conn, thread_id)
        if not has_card_tables(self.conn):
            return None
        card = card_header(self.conn, self.threads, thread_id)
        if card is None:
            return None
        rows = self.conn.execute(
            "SELECT * FROM (" + self.target + ") WHERE thread_id=? ORDER BY sent_at,id",  # noqa: S608
            (thread_id,),
        ).fetchall()
        if not rows:
            return None
        visible = {row["id"] for row in rows}
        lines = card_mails(self.conn, thread_id)
        mails = []
        for row in rows:
            mid = row["id"]
            role, line = lines.get(mid, (None, ""))
            mails.append(
                CardMail(
                    mid,
                    row["sent_at"],
                    row["sender_name"] or row["sender_address"] or "(보낸 사람 없음)",
                    role,
                    line,
                    mid not in lines,
                )
            )
        items = tuple(
            CardItem(**dict(item)) for item in card_items(self.conn, thread_id) if item["mail_id"] in visible
        )
        fmt = int(card["format"])
        issues = self._build_issues(thread_id, visible) if fmt >= 2 else ()
        indexed_ids = {
            int(row["id"]) for row in rows if current_state(self.conn, int(row["id"])) == "indexed"
        }
        reflected_count = sum(1 for mid in indexed_ids if lines.get(mid, (None, ""))[1])
        total_count = len(indexed_ids)
        state_mail_id = card["state_mail_id"] if card["state_mail_id"] in visible else None
        newest = sorted(rows, key=lambda row: (row["time"], row["id"]), reverse=True)
        representative = next((row for row in newest if not row["is_restored"]), newest[0])
        count = Counter(item.kind for item in items)
        return CardDetail(
            CardLine(
                thread_id,
                card["subject"],
                newest[0]["time"],
                len(rows),
                card["status"],
                CardState(card["state"]),
                card["summary"],
                CardCounts(**count),
                self.conn.execute(FAVORITES + " WHERE thread_id=?", (thread_id,)).fetchone() is not None,
            ),
            card["detail"],
            tuple(mailbox_participants(self.conn, representative, newest)),
            min((row["sent_at"] or row["time"] for row in rows if row["sent_at"] or row["time"]), default=""),
            card["method"],
            card["model"],
            card["created_at"],
            bool(card["truncated"]),
            sum(mail.after_card for mail in mails),
            state_mail_id,
            card["state_quote"] if state_mail_id else "",
            tuple(mails),
            items,
            fmt,
            issues,
            reflected_count,
            total_count,
        )

    def _build_issues(self, thread_id: int, visible: set[int]) -> tuple[CardIssue, ...]:
        issue_rows, history_rows, item_rows, link_rows = card_issues(self.conn, thread_id)
        if not issue_rows:
            return ()
        visible_items = [row for row in item_rows if int(row["mail_id"]) in visible]
        superseded_by: dict[tuple[int, int], str] = {}
        for row in visible_items:
            if row["replaces_issue_no"] is not None and row["replaces_item_no"] is not None:
                key = (int(row["replaces_issue_no"]), int(row["replaces_item_no"]))
                superseded_by[key] = f"I{int(row['issue_no'])}-{int(row['item_no'])}"

        items_by_issue: dict[int, list[CardIssueItem]] = {}
        for row in visible_items:
            ino, item_no = int(row["issue_no"]), int(row["item_no"])
            replaces = (
                f"I{int(row['replaces_issue_no'])}-{int(row['replaces_item_no'])}"
                if row["replaces_issue_no"] is not None and row["replaces_item_no"] is not None
                else None
            )
            items_by_issue.setdefault(ino, []).append(
                CardIssueItem(
                    no=f"I{ino}-{item_no}",
                    kind=str(row["kind"]),
                    text=str(row["text"]),
                    mail_id=int(row["mail_id"]),
                    owner=str(row["owner"]),
                    due=str(row["due"]),
                    direction=str(row["direction"]),
                    state=str(row["item_state"]),
                    replaces=replaces,
                    superseded_by=superseded_by.get((ino, item_no)),
                )
            )

        histories_by_issue: dict[int, list[CardHistory]] = {}
        for row in history_rows:
            if int(row["mail_id"]) not in visible:
                continue
            histories_by_issue.setdefault(int(row["issue_no"]), []).append(
                CardHistory(
                    seq=int(row["seq"]),
                    status=str(row["status"]),
                    reason=str(row["reason"]),
                    mail_id=int(row["mail_id"]),
                    at=str(row["at"]),
                )
            )

        links_by_issue: dict[int, list[str]] = {}
        for row in link_rows:
            a, b = int(row["a"]), int(row["b"])
            links_by_issue.setdefault(a, []).append(f"I{b}")
            links_by_issue.setdefault(b, []).append(f"I{a}")

        result: list[CardIssue] = []
        for row in issue_rows:
            no = int(row["no"])
            mid = int(row["mail_id"])
            judgment_visible = mid in visible
            issue_items = tuple(items_by_issue.get(no, ()))
            issue_histories = tuple(histories_by_issue.get(no, ()))
            if not judgment_visible and not issue_items and not issue_histories:
                continue
            result.append(
                CardIssue(
                    no=f"I{no}",
                    title=str(row["title"]),
                    status=str(row["status"]),
                    judgment=str(row["judgment"]) if judgment_visible else "",
                    mail_id=mid if judgment_visible else 0,
                    history=issue_histories,
                    items=issue_items,
                    links=tuple(links_by_issue.get(no, ())),
                )
            )
        return tuple(result)

    def evidence(self, thread_id: int, ref: str) -> EvidenceContext | None:
        thread_id = resolve_thread(self.conn, thread_id)
        if not has_card_tables(self.conn):
            return None
        row = card_evidence_row(self.conn, thread_id, ref)
        if row is None:
            return None
        mail_id, quote = row
        visible = self.conn.execute(
            "SELECT 1 FROM (" + self.target + ") WHERE thread_id=? AND id=? LIMIT 1",  # noqa: S608
            (thread_id, mail_id),
        ).fetchone()
        if visible is None:
            return None
        body = self.conn.execute("SELECT new_body_md FROM mail_body WHERE mail_id=?", (mail_id,)).fetchone()
        if body is None:
            return None
        ctx = excerpt_context(str(body["new_body_md"]), quote, sentences=2, limit=600)
        if ctx is None:
            return None
        return EvidenceContext(mail_id=mail_id, before=ctx[0], quote=ctx[1], after=ctx[2])


def card_services(store: Store) -> tuple[CardQueryPort, Callable[[], None]]:
    conn = store.reader()
    # 목록·항목 수·상세를 물결 적재 중에도 같은 시점의 스냅숏에서 읽는다.
    conn.execute("BEGIN")
    return CardQuery(conn), conn.close


def set_card_favorite(source: Store, thread_id: int, favorite: bool) -> bool:
    store = Store(source.data_dir, config=source.config)
    try:
        with store.batch() as conn:
            if (
                not has_card_tables(conn)
                or not conn.execute(
                    "SELECT 1 FROM thread_card c JOIN (" + mailbox_target() + ") m"  # noqa: S608
                    " ON m.thread_id=c.thread_id WHERE c.thread_id=? LIMIT 1",
                    (thread_id,),
                ).fetchone()
            ):
                return False
            if favorite:
                conn.execute("INSERT OR IGNORE INTO thread_card_favorite VALUES (?)", (thread_id,))
            else:
                conn.execute("DELETE FROM thread_card_favorite WHERE thread_id=?", (thread_id,))
        return True
    finally:
        store.close()
