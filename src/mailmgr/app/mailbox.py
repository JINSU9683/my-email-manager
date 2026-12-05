"""기능별 읽기 함수를 연결하는 MailboxQueryPort 구현."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from typing import Any

from mailmgr.core.config import ConfigStore, default_config_store
from mailmgr.core.config.start_date import cutoff_literal, load_cutoff
from mailmgr.core.markdown.text import plain_text
from mailmgr.core.store import Store
from mailmgr.features.ingestion.mailbox import (
    mailbox_body,
    mailbox_facets,
    mailbox_filter,
    mailbox_participants,
    mailbox_relation,
)
from mailmgr.features.ingestion.merge import representative
from mailmgr.features.interpretation.mailbox import mailbox_summary
from mailmgr.features.search.mailbox import MailboxIndexReader
from mailmgr.features.triage.mailbox import mailbox_states, owner_filter
from mailmgr.features.viewer.mailbox import (
    MailboxCursor,
    MailboxFilter,
    MailboxLine,
    MailboxPage,
    MailboxQueryPort,
)

SETTING = "mailbox.show_interpretation_pending"


def mailbox_settings(config: ConfigStore) -> dict[str, bool]:
    return {"show_interpretation_pending": config.get(SETTING, False)}


def save_mailbox_settings(config: ConfigStore, value: bool) -> dict[str, bool]:
    config.set(SETTING, value)
    return mailbox_settings(config)


def mailbox_target(cutoff: str | None = None) -> str:
    """메일함 대상. `cutoff`가 있으면 가져오기 시작일보다 이른·날짜 없는 메일을 뺀다."""
    return (
        "SELECT i.*,s.state FROM ("  # noqa: S608 - 기능이 제공하는 고정 SQL, 값은 모두 바인딩
        + mailbox_relation()
        + ") i JOIN ("
        + mailbox_states()
        + ") s ON s.mail_id=i.id"
        + (" WHERE i.time>=" + cutoff_literal(cutoff) if cutoff else "")
    )


class MailboxQuery:
    def __init__(self, conn: sqlite3.Connection, config: ConfigStore | None = None) -> None:
        self.config = config or default_config_store()
        self.conn = conn
        self.target = mailbox_target(load_cutoff(self.config))
        self.cte = "WITH target AS NOT MATERIALIZED (" + self.target + ") "
        self.index = MailboxIndexReader(conn)

    def _rows(self, sql: str, args: list[Any] | tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        return self.conn.execute(self.cte + sql, args).fetchall()

    def _line(self, rows: list[sqlite3.Row], identifier: int, time: str, *, grouped: bool) -> MailboxLine:
        ordered = sorted(rows, key=lambda r: (r["time"], r["id"]), reverse=True)
        recent = next((r for r in ordered if not r["is_restored"]), ordered[0]) if grouped else ordered[0]
        mid = int(recent["id"])
        people = mailbox_participants(self.conn, recent, ordered if grouped else ())
        summary, pending = mailbox_summary(self.conn, mid, recent["state"], bool(recent["is_restored"]))
        body, signature = mailbox_body(self.conn, mid)
        if signature.strip() and body.rstrip().endswith(signature.strip()):
            body = body.rstrip()[: -len(signature.strip())].rstrip()
        return MailboxLine(
            identifier,
            mid,
            recent["thread_id"],
            recent["subject"] or "(제목 없음)",
            time,
            tuple(people[:3]),
            len(people),
            len(rows),
            summary if summary is not None else " ".join(plain_text(body).split())[:100],
            summary is None,
            any(r["has_attachments"] for r in rows),
            bool(recent["is_restored"]),
            recent["state"] == "record_only",
            not self.index.indexed(mid, recent["state"]),
            pending,
        )

    def page(self, filters: MailboxFilter, cursor: MailboxCursor | None, limit: int = 50) -> MailboxPage:
        where, args = mailbox_filter(
            folders=filters.folders,
            start=filters.start,
            end=filters.end,
            sender=filters.sender,
            participant=filters.participant,
            has_attachment=filters.has_attachment,
            q=filters.q,
        )
        if filters.state:
            where += " AND m.state=?"
            args.append(filters.state)
        if filters.recipient:
            owner_sql, owner_args = owner_filter(
                self.conn, "to" if filters.recipient == "to_me" else "cc", self.config
            )
            where += " AND " + owner_sql
            args.extend(owner_args)
        boundary = " WHERE (time,id)<(?,?)" if cursor else ""
        if filters.view == "thread":
            selection = (
                "SELECT COALESCE(m.thread_id,-m.id) AS id,MAX(m.time) AS time FROM target m "  # noqa: S608
                "GROUP BY COALESCE(m.thread_id,-m.id) HAVING MAX(CASE WHEN " + where + " THEN 1 ELSE 0 END)"
            )
            sql = "SELECT * FROM (" + selection + ")" + boundary  # noqa: S608
        else:
            sql = "SELECT * FROM (SELECT m.id,m.time FROM target m WHERE " + where + ")" + boundary  # noqa: S608
        if cursor:
            args.extend([cursor.time, cursor.id])
        args.append(limit + 1)
        selected = self._rows(sql + " ORDER BY time DESC,id DESC LIMIT ?", args)
        items = []
        for key in selected[:limit]:
            grouped = filters.view == "thread"
            rows = self._rows(
                "SELECT * FROM target WHERE " + ("thread_id=?" if grouped and key["id"] > 0 else "id=?"),  # noqa: S608
                (abs(key["id"]),),
            )
            items.append(self._line(rows, key["id"], key["time"], grouped=grouped))
        next_cursor = (
            MailboxCursor(selected[limit - 1]["time"], selected[limit - 1]["id"]).encode()
            if len(selected) > limit
            else None
        )
        has_mail = bool(items or self._rows("SELECT 1 FROM target LIMIT 1"))
        return MailboxPage(
            tuple(items), next_cursor, has_mail, mailbox_settings(self.config)["show_interpretation_pending"]
        )

    def thread(self, thread_id: int) -> tuple[MailboxLine, ...]:
        thread_id = representative(self.conn, thread_id)
        rows = self._rows("SELECT * FROM target WHERE thread_id=? ORDER BY time DESC,id DESC", (thread_id,))
        return tuple(self._line([r], r["id"], r["time"], grouped=False) for r in rows)

    def facets(self, prefix: str) -> dict[str, Any]:
        return mailbox_facets(self.conn, self.target, prefix)


def mailbox_services(store: Store) -> tuple[MailboxQueryPort, Callable[[], None]]:
    conn = store.reader()
    # 물결 적재가 동시에 진행되어도 목록 선택과 세부 자료가 같은 시점의 자료를 읽는다.
    conn.execute("BEGIN")
    return MailboxQuery(conn, store.config), conn.close
