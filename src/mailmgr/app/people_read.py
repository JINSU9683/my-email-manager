"""사람 목록·인물 기본 카드·주고받은 메일 읽기 포트(설계: design-docs/person-card-design.md 4절)."""

from __future__ import annotations

import builtins
import json
import sqlite3
from collections.abc import Sequence
from dataclasses import astuple, dataclass
from typing import Literal, Protocol

from mailmgr.core.config.start_date import cutoff_literal
from mailmgr.core.contacts import (
    SignatureFields,
    contact_fields,
    is_department,
    split_signature_rule,
)
from mailmgr.core.store.quote_links import ELIGIBLE_MAIL_STATE, MAIL_STAMP
from mailmgr.features.interpretation.domain.person_history import (
    HistoryRow,
    SigPoint,
    history_rows,
    join_team,
    year_month,
)
from mailmgr.features.interpretation.person_cards import parse_summary_md
from mailmgr.features.interpretation.person_targets import (
    automatic_addresses,
    direct_counts,
    eligible_sent_from,
    is_automatic,
)
from mailmgr.features.qa.domain.people import merge_candidates, query_tokens

SortKey = Literal["direct", "name", "recent"]


class PeopleLookup(Protocol):
    """주소록 색인에서 주소를 찾는다. 색인이 없으면 ready()가 거짓이다."""

    def ready(self) -> bool: ...
    def keyword(self, query: str, *, limit: int = 200) -> list[str]: ...
    def similar(self, query: str, *, limit: int = 200) -> list[tuple[str, float]]: ...


@dataclass
class PersonSummary:
    address: str
    name: str
    org: str
    dept: str
    title: str
    direct: int
    sent: int
    detail: bool


@dataclass
class ThreadLine:
    thread_id: int
    title: str
    start: str
    end: str
    has_card: bool
    role: str | None


@dataclass
class PersonCard:
    summary: PersonSummary
    first: str
    last: str
    thread_count: int
    history: list[HistoryRow]
    work_summary: list[str] | None
    threads: list[ThreadLine]


@dataclass(frozen=True)
class PersonMail:
    id: int
    subject: str
    at: str
    direction: Literal["sent", "received"]


@dataclass(frozen=True)
class _PersonEntry:
    summary: PersonSummary
    last_at: str
    names: tuple[str, ...]
    past_fields: tuple[str, ...]


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type IN ('table','view') AND name=?",
        (name,),
    ).fetchone()
    return row is not None


def _mail_time_expr() -> str:
    return "COALESCE(NULLIF(m.sent_at,''),NULLIF(m.received_at,''),m.created_at,'')"


def _personal_word(name: str) -> str:
    parts = name.split()
    first = parts[0] if parts else ""
    return "" if is_department(first) else first.casefold()


def _parse_offset(cursor: str | None) -> int:
    if not cursor:
        return 0
    try:
        value = int(cursor)
    except ValueError:
        return 0
    return max(0, value)


def _parse_mail_cursor(cursor: str | None) -> tuple[str, int] | None:
    if not cursor or "|" not in cursor:
        return None
    at, _, raw_id = cursor.rpartition("|")
    try:
        return at, int(raw_id)
    except ValueError:
        return None


class PeopleReader:
    """요청 스레드가 소유한 읽기 연결로 사람 목록·인물 카드·주고받은 메일을 읽는다."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        my_addresses: frozenset[str],
        min_direct: int,
        *,
        cutoff: str | None = None,
        people: PeopleLookup | None = None,
    ) -> None:
        self.conn = conn
        self.my_addresses = frozenset(a.strip().lower() for a in my_addresses if a and a.strip())
        self.min_direct = max(1, int(min_direct))
        self.cutoff = cutoff
        self.people = people

    def _signature_rows(
        self, addresses: Sequence[str] | None = None
    ) -> dict[str, list[tuple[SignatureFields, str | None, str | None, int, str]]]:
        """주소 → [(칸, first_at, last_at, mail_id, sender_name)]."""
        from_sql, where_sql = eligible_sent_from(self.conn, self.cutoff)
        has_fields = _has_table(self.conn, "signature_fields")
        cols = (
            "f.org AS f_org,f.dept AS f_dept,f.title AS f_title,f.sig_hash IS NOT NULL AS has_fields"
            if has_fields
            else "'' AS f_org,'' AS f_dept,'' AS f_title,0 AS has_fields"
        )
        join_f = " LEFT JOIN signature_fields f ON f.sig_hash=cs.sig_hash" if has_fields else ""
        wanted = list(addresses) if addresses is not None else None
        if wanted is not None and not wanted:
            return {}
        only_cs = f" AND cs.address IN ({','.join('?' for _ in wanted)})" if wanted is not None else ""
        only_c = f" WHERE address IN ({','.join('?' for _ in wanted)})" if wanted is not None else ""
        contact_names = {
            str(a): tuple(json.loads(n or "[]"))
            for a, n in self.conn.execute(
                "SELECT address,names FROM contact" + only_c,  # noqa: S608 - 고정 SQL
                wanted or [],
            )
        }
        sql = (
            f"SELECT cs.address,cs.signature,cs.first_at,cs.last_at,cs.mail_id,"  # noqa: S608
            f"COALESCE(m.sender_name,'') AS sender_name,{cols}"
            f" FROM contact_signature cs"
            f" JOIN mail m ON m.id=cs.mail_id"
            + (" JOIN mail_status s ON s.mail_id=m.id" if "mail_status" in from_sql else "")
            + f"{join_f}"
            f" WHERE {where_sql}{only_cs}"
        )
        result: dict[str, list[tuple[SignatureFields, str | None, str | None, int, str]]] = {}
        for row in self.conn.execute(sql, wanted or []):
            addr = str(row["address"])
            names = contact_names.get(addr, ())
            # 열 번호가 아니라 이름으로 읽는다(보낸 사람 이름 열이 끼어 칸이 한 칸씩 밀린 적이 있다).
            if row["has_fields"]:
                fields = SignatureFields(row["f_org"] or "", row["f_dept"] or "", row["f_title"] or "")
            else:
                fields = split_signature_rule(str(row["signature"]), names)
            sender_name = str(row["sender_name"] or "").strip() or (names[0] if names else "")
            result.setdefault(addr, []).append(
                (fields, row["first_at"], row["last_at"], int(row["mail_id"]), sender_name)
            )
        return result

    def snapshot_entries(self) -> list[_PersonEntry]:
        """보낸 메일이 있는 모든 사람(나 제외)의 목록 원천을 한 번에 집계한다."""
        from_sql, where_sql = eligible_sent_from(self.conn, self.cutoff)
        mine = sorted(self.my_addresses)
        not_me = f" AND lower(m.sender_address) NOT IN ({','.join('?' for _ in mine)})" if mine else ""
        sent_rows = self.conn.execute(
            "SELECT lower(m.sender_address) AS addr, COUNT(*) AS n,"
            f" MAX({_mail_time_expr()}) AS last_at {from_sql}"
            f" WHERE {where_sql}{not_me}"
            " GROUP BY lower(m.sender_address)",
            mine,
        ).fetchall()
        if not sent_rows:
            return []
        sent_stats = {str(r["addr"]): (int(r["n"]), str(r["last_at"] or "")) for r in sent_rows}
        contacts = {
            str(r["address"]): tuple(json.loads(r["names"] or "[]"))
            for r in self.conn.execute("SELECT address,names FROM contact")
            if str(r["address"]) in sent_stats
        }
        if not contacts:
            return []
        direct = direct_counts(self.conn, self.my_addresses, cutoff=self.cutoff)
        candidates = [a for a in contacts if direct.get(a, 0) >= self.min_direct]
        auto = automatic_addresses(self.conn, candidates, cutoff=self.cutoff)
        visible_cards = (
            {
                str(r[0])
                for r in self.conn.execute("SELECT address FROM person_card WHERE status='done' AND hidden=0")
            }
            if _has_table(self.conn, "person_card")
            else set()
        )
        sigs = self._signature_rows(list(contacts))

        entries: list[_PersonEntry] = []
        for addr, names in contacts.items():
            sent_n, last_at = sent_stats[addr]
            dir_n = direct.get(addr, 0)
            mine_sigs = sigs.get(addr, [])
            field_entries = [(f, last_s, mid) for f, _, last_s, mid, _ in mine_sigs]
            fields, _ = contact_fields(field_entries, names)
            name = names[0] if names else addr.split("@")[0]
            past = tuple(dict.fromkeys(v for f, _, _, _, _ in mine_sigs for v in astuple(f) if v))
            summary = PersonSummary(
                address=addr,
                name=name,
                org=fields.org,
                dept=fields.dept,
                title=fields.title,
                direct=dir_n,
                sent=sent_n,
                detail=dir_n >= self.min_direct and addr not in auto and addr in visible_cards,
            )
            entries.append(_PersonEntry(summary, last_at, names, past))
        return entries

    def filter_and_page(
        self,
        entries: Sequence[_PersonEntry],
        q: str,
        sort: SortKey,
        cursor: str | None,
        limit: int = 50,
    ) -> tuple[list[PersonSummary], str | None]:
        """미리 집계한 목록에서 검색·정렬·커서 페이지네이션을 수행한다."""
        limit = max(1, min(200, int(limit)))
        text = " ".join(q.split())
        by_addr = {e.summary.address: e for e in entries}

        if text:
            matched = self._search_addresses(text, entries)
            pool = [by_addr[a] for a in matched if a in by_addr]
        else:
            pool = list(entries)

        if sort == "name":
            pool.sort(key=lambda e: (e.summary.name.casefold(), e.summary.address))
        elif sort == "recent":
            pool.sort(key=lambda e: (e.last_at, e.summary.address), reverse=True)
        else:
            pool.sort(
                key=lambda e: (
                    -e.summary.direct,
                    -e.summary.sent,
                    e.summary.name.casefold(),
                    e.summary.address,
                )
            )

        offset = _parse_offset(cursor)
        page = pool[offset : offset + limit]
        next_cursor = str(offset + limit) if offset + limit < len(pool) else None
        return [e.summary for e in page], next_cursor

    def _search_addresses(self, text: str, entries: Sequence[_PersonEntry]) -> list[str]:
        tokens = query_tokens(text)
        if not tokens:
            return [e.summary.address for e in entries]
        exact = [
            e.summary.address
            for e in entries
            if text.casefold() == e.summary.address
            or any(t in {n.casefold(), _personal_word(n)} for n in e.names if n.strip() for t in tokens)
        ]
        if self.people is not None and self.people.ready():
            keyword = self.people.keyword(text, limit=200)
            vector = self.people.similar(text, limit=200)
            return merge_candidates(keyword, vector, exact)
        # 색인이 아직 없으면 이름·주소·서명 칸의 부분 일치로 찾는다.
        hits: dict[str, int] = {}
        for e in entries:
            hay = " ".join(
                [
                    e.summary.address,
                    *e.names,
                    e.summary.org,
                    e.summary.dept,
                    e.summary.title,
                    *e.past_fields,
                ]
            ).casefold()
            n = sum(t in hay for t in tokens)
            if n:
                hits[e.summary.address] = n
        keyword = sorted(hits, key=lambda a: (-hits[a], a))
        return merge_candidates(keyword, [], exact)

    def list(
        self,
        q: str,
        sort: SortKey,
        cursor: str | None,
        limit: int = 50,
    ) -> tuple[list[PersonSummary], str | None]:
        return self.filter_and_page(self.snapshot_entries(), q, sort, cursor, limit)

    def card(self, address: str) -> PersonCard | None:
        addr = address.strip().lower()
        if not addr or addr in self.my_addresses:
            return None
        contact = self.conn.execute("SELECT names FROM contact WHERE address=?", (addr,)).fetchone()
        if contact is None:
            return None
        from_sql, where_sql = eligible_sent_from(self.conn, self.cutoff)
        stat = self.conn.execute(
            f"SELECT COUNT(*) AS n, MIN({_mail_time_expr()}) AS first_at,"
            f" MAX({_mail_time_expr()}) AS last_at {from_sql}"
            f" WHERE {where_sql} AND lower(m.sender_address)=?",
            (addr,),
        ).fetchone()
        if stat is None or int(stat["n"] or 0) == 0:
            return None
        sent_n = int(stat["n"])
        first_ym = year_month(stat["first_at"])
        last_ym = year_month(stat["last_at"])

        direct_n = self._direct_count_one(addr)
        eligible = direct_n >= self.min_direct and not is_automatic(self.conn, addr, cutoff=self.cutoff)
        work_summary, role_map = self._detail_content(addr) if eligible else (None, {})
        has_detail = work_summary is not None

        names = tuple(json.loads(contact["names"] or "[]"))
        sigs = self._signature_rows([addr]).get(addr, [])
        field_entries = [(f, last_s, mid) for f, _, last_s, mid, _ in sigs]
        fields, _ = contact_fields(field_entries, names)
        name = names[0] if names else addr.split("@")[0]

        points: list[SigPoint] = []
        for f, first_s, last_s, _, sender_name in sigs:
            t_first = str(first_s or last_s or "")
            t_last = str(last_s or first_s or "")
            points.append(SigPoint(t_first, f.org, f.dept, f.title, sender_name))
            if t_last and t_last != t_first:
                points.append(SigPoint(t_last, f.org, f.dept, f.title, sender_name))
        history = history_rows(points)
        if not history:
            team = join_team(fields.org, fields.dept)
            if team or fields.title:
                history = [HistoryRow(first_ym, None, name, team, fields.title)]

        threads = self._threads(addr, role_map if has_detail else {})
        summary = PersonSummary(
            address=addr,
            name=name,
            org=fields.org,
            dept=fields.dept,
            title=fields.title,
            direct=direct_n,
            sent=sent_n,
            detail=has_detail,
        )
        return PersonCard(
            summary=summary,
            first=first_ym,
            last=last_ym,
            thread_count=len(threads),
            history=history,
            work_summary=work_summary,
            threads=threads,
        )

    def _detail_content(self, addr: str) -> tuple[builtins.list[str] | None, dict[int, str]]:
        if not _has_table(self.conn, "person_card"):
            return None, {}
        row = self.conn.execute(
            "SELECT summary_md FROM person_card WHERE address=? AND status='done' AND hidden=0",
            (addr,),
        ).fetchone()
        if row is None:
            return None, {}
        lines = parse_summary_md(str(row["summary_md"] or ""))
        if not lines:
            return None, {}
        roles = {
            int(r["thread_id"]): str(r["role"])
            for r in self.conn.execute(
                "SELECT thread_id, role FROM person_card_role WHERE address=?", (addr,)
            )
            if str(r["role"] or "").strip()
        }
        return lines, roles

    def _direct_count_one(self, addr: str) -> int:
        if not self.my_addresses:
            return 0
        mine = sorted(self.my_addresses)
        from_sql, where_sql = eligible_sent_from(self.conn, self.cutoff)
        marks = ",".join("?" for _ in mine)
        row = self.conn.execute(
            f"SELECT COUNT(*) {from_sql}"  # noqa: S608 - 고정 SQL
            f" WHERE {where_sql} AND lower(m.sender_address)=?"
            " AND EXISTS ("
            "  SELECT 1 FROM recipient r"
            f"  WHERE r.mail_id=m.id AND r.kind='to' AND lower(r.address) IN ({marks})"
            " )",
            [addr, *mine],
        ).fetchone()
        return int(row[0]) if row else 0

    def _threads(self, addr: str, roles: dict[int, str] | None = None) -> builtins.list[ThreadLine]:
        role_map = roles or {}
        from_sql, where_sql = eligible_sent_from(self.conn, self.cutoff)
        has_tc = _has_table(self.conn, "thread_card")
        tc_col = "MAX(CASE WHEN tc.thread_id IS NOT NULL THEN 1 ELSE 0 END) AS has_card" if has_tc else "0"
        tc_join = " LEFT JOIN thread_card tc ON tc.thread_id=t.id AND tc.status='done'" if has_tc else ""
        rows = self.conn.execute(
            "SELECT tm.thread_id,"
            " COALESCE(NULLIF(t.title,''), MIN(m.subject), '(제목 없음)') AS title,"
            f" MIN({_mail_time_expr()}) AS min_at,"
            f" MAX({_mail_time_expr()}) AS max_at,"
            f" {tc_col}"
            f" {from_sql}"
            " JOIN thread_member tm ON tm.mail_id=m.id"
            " JOIN thread t ON t.id=tm.thread_id"
            f"{tc_join}"
            f" WHERE {where_sql} AND lower(m.sender_address)=?"
            " GROUP BY tm.thread_id"
            " ORDER BY max_at DESC, tm.thread_id DESC",
            (addr,),
        ).fetchall()
        return [
            ThreadLine(
                thread_id=int(r["thread_id"]),
                title=str(r["title"] or "(제목 없음)"),
                start=year_month(r["min_at"]),
                end=year_month(r["max_at"]),
                has_card=bool(r[4]),
                role=role_map.get(int(r["thread_id"])),
            )
            for r in rows
        ]

    def mails(
        self,
        address: str,
        cursor: str | None,
        limit: int = 20,
    ) -> tuple[builtins.list[PersonMail], str | None]:
        """그 사람이 보내거나 받은 대상 메일(복원 제외)을 최근 순으로 돌려준다."""
        addr = address.strip().lower()
        if not addr:
            return [], None
        limit = max(1, min(100, int(limit)))
        has_status = _has_table(self.conn, "mail_status")
        join = " JOIN mail_status s ON s.mail_id=m.id" if has_status else ""
        parts = ["m.is_restored=0"]
        if has_status:
            parts.append(f"s.state IN {ELIGIBLE_MAIL_STATE}")
        if self.cutoff:
            parts.append(f"({MAIL_STAMP})>={cutoff_literal(self.cutoff)}")
        parts.append(
            "(lower(COALESCE(m.sender_address,''))=?"
            " OR EXISTS (SELECT 1 FROM recipient r"
            "  WHERE r.mail_id=m.id AND r.kind IN ('to','cc') AND lower(r.address)=?))"
        )
        args: list[object] = [addr, addr]
        time_expr = _mail_time_expr()
        parsed = _parse_mail_cursor(cursor)
        if parsed is not None:
            parts.append(f"({time_expr}, m.id) < (?, ?)")
            args.extend([parsed[0], parsed[1]])
        rows = self.conn.execute(
            f"SELECT m.id, COALESCE(NULLIF(m.subject,''), '(제목 없음)') AS subject,"  # noqa: S608
            f" {time_expr} AS at,"
            " CASE WHEN lower(COALESCE(m.sender_address,''))=? THEN 'sent' ELSE 'received' END AS direction"
            f" FROM mail m{join}"
            " WHERE " + " AND ".join(parts) + " ORDER BY at DESC, m.id DESC LIMIT ?",
            [addr, *args, limit + 1],
        ).fetchall()
        has_more = len(rows) > limit
        page = rows[:limit]
        items = [
            PersonMail(
                id=int(r["id"]),
                subject=str(r["subject"]),
                at=str(r["at"] or ""),
                direction="sent" if r["direction"] == "sent" else "received",
            )
            for r in page
        ]
        next_cursor = f"{items[-1].at}|{items[-1].id}" if has_more and items else None
        return items, next_cursor
