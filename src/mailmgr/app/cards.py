"""대상 메일과 해석 결과를 스레드 카드 탭의 읽기 모델로 조립한다."""

import sqlite3
from collections import Counter
from collections.abc import Callable

from mailmgr.app.mailbox import mailbox_target
from mailmgr.core.store import Store
from mailmgr.features.ingestion.mailbox import mailbox_participants, mailbox_threads
from mailmgr.features.ingestion.merge import representative as resolve_thread
from mailmgr.features.interpretation.card_read import (
    card_candidates,
    card_header,
    card_item_counts,
    card_items,
    card_mails,
    has_card_tables,
    has_target_cards,
)
from mailmgr.features.viewer.cards import (
    CardCounts,
    CardCursor,
    CardDetail,
    CardFilter,
    CardItem,
    CardLine,
    CardMail,
    CardPage,
    CardQueryPort,
    CardSort,
    CardState,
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
        )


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
