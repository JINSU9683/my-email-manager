"""기능 소유의 읽기 함수를 연결하는 질문용 읽기 어댑터."""

from __future__ import annotations

import json
import re
import sqlite3
import time as clock
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import suppress
from dataclasses import astuple, replace
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path, PurePosixPath
from threading import Lock
from typing import Any, Protocol

from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

from mailmgr.core.config import ConfigStore, default_config_store
from mailmgr.core.config.profile import load_profile
from mailmgr.core.config.start_date import cutoff_literal, load_cutoff
from mailmgr.core.contacts import contact_fields, field_changes, is_department
from mailmgr.core.markdown.documents import label
from mailmgr.core.store import BlobStore
from mailmgr.core.store.db import BLOB_DIR
from mailmgr.core.store.quote_links import eligible_since
from mailmgr.features.attachments.qa_read import blobs_with_text, doc_versions, extracted_text, image_info
from mailmgr.features.ingestion.mailbox import mailbox_filter
from mailmgr.features.ingestion.okf import listed_attachments, mail_document_path
from mailmgr.features.ingestion.qa_read import (
    attachment_hashes,
    attachment_hashes_matching,
    attachment_matches,
    attachment_names,
    attachments_named,
    body,
    conversation_threads,
    files,
    has_auto_marker,
    like_pattern,
    mail_relation,
    mails_with_blob,
    mails_with_text,
    recipients,
    replied_after,
    thread_attachment_blobs,
    thread_parents,
    threads_with_blob,
)
from mailmgr.features.interpretation.adapters.images import to_png
from mailmgr.features.interpretation.qa_read import (
    blobs_with_interpretation,
    file_interpretation,
    summary,
    thread_card,
    thread_card_summary,
)
from mailmgr.features.qa.domain.grep import like_key, matching_lines, squash
from mailmgr.features.qa.domain.okf import (
    MAIL_DOCUMENT,
    THREAD_DOCUMENT,
    OkfName,
    mail_document,
    okf_link,
    safe_okf_path,
    thread_path,
)
from mailmgr.features.qa.domain.people import merge_candidates, query_tokens
from mailmgr.features.qa.domain.person_filter import PersonFilter, parse_person
from mailmgr.features.qa.domain.threads import rank_related, subject_tokens, subjects_related
from mailmgr.features.qa.domain.unreplied import addressed
from mailmgr.features.qa.ports import (
    AttachmentFile,
    AttachmentMatches,
    CardItem,
    ContactRecord,
    FileRef,
    FileVersion,
    GrepHit,
    GrepResult,
    GrepTarget,
    Identity,
    MailDetails,
    MailGroup,
    MailQuery,
    MailRow,
    MailText,
    PeriodThread,
    PeriodThreads,
    RelatedThread,
    SqlResult,
    ThreadCard,
    ThreadMember,
    ThreadStatus,
    UnrepliedCandidate,
)
from mailmgr.features.search.domain.filenames import filename_key
from mailmgr.features.search.people import signature_entries
from mailmgr.features.search.quotes import QUOTE_LABEL, quote_blocks, quote_text
from mailmgr.features.triage.domain.rules import is_noreply
from mailmgr.features.triage.mailbox import mailbox_states, owner_identity

# 모든 대상 메일에서 찾을 때 파이썬으로 다시 비교하는 최신 메일 수
GREP_MAILS = 200

# 읽기 연결은 요청마다 새로 열지만 문서 머리는 프로세스에서 공유한다.
_OKF_HEADERS: dict[Path, dict[Path, tuple[int, int, Mapping[str, Any]]]] = {}
_OKF_HEADERS_LOCK = Lock()


def _boundary(value: str | None, *, end: bool = False) -> str | None:
    if value is None:
        return None
    day = date.fromisoformat(value) + timedelta(days=int(end))
    return datetime.combine(day, time.min).astimezone(UTC).isoformat().replace("+00:00", "Z")


class FilenameLookup(Protocol):
    """첨부 이름 색인에서 이름 키를 찾는다. 색인이 없거나 비면 빈 목록이다."""

    def keyword(self, name: str) -> list[str]: ...
    def similar(self, name: str, *, limit: int = 5) -> list[str]: ...


class PeopleLookup(Protocol):
    """주소록 색인에서 주소를 찾는다. 색인이 없으면 ready()가 거짓이다."""

    def ready(self) -> bool: ...
    def keyword(self, query: str) -> list[str]: ...
    def similar(self, query: str) -> list[tuple[str, float]]: ...


# sql_search: 질문용 표(임시 표로 만든 뷰)만 읽기, 1초, 세는 행 상한.
SQL_VIEWS = frozenset({"mails", "recipients", "attachments"})
SQL_TIMEOUT_S = 1.0
SQL_MAX_ROWS = 10000
_SQL_ALLOWED = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE}


def _sql_authorizer(
    real_tables: frozenset[str],
) -> Callable[[int, str | None, str | None, str | None, str | None], int]:
    """질문용 임시 표 읽기와 SELECT·함수만 허용한다. 원 표 읽기·PRAGMA·쓰기는 막는다.

    count(*)처럼 열을 읽지 않는 접근과 CTE 접근은 열 이름 ''·DB 없음으로 온다.
    그 이름이 원 표가 아닐 때만 허용한다.
    """

    def authorize(
        action: int, first: str | None, second: str | None, db: str | None, source: str | None
    ) -> int:
        if action in _SQL_ALLOWED:
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_READ:
            if db == "temp" and first in SQL_VIEWS:
                return sqlite3.SQLITE_OK
            if db is None and second == "" and (first or "").lower() not in real_tables:
                return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY

    return authorize


def _sql_value(value: object) -> object:
    return "<binary>" if isinstance(value, bytes | memoryview) else value


def _person_match(name: str, address: str, person: PersonFilter, owners: list[str]) -> tuple[str, list[Any]]:
    """이름·주소에 글자가 들었거나(me면 내 주소 중 하나와 같은) 조건. 내 주소를 모르면 me는 거짓이다."""
    if person.me:
        if not owners:
            return "0", []
        return f"lower(COALESCE({address},'')) IN ({','.join('?' for _ in owners)})", list(owners)
    if person.exact:
        return f"lower(COALESCE({address},''))=?", [person.text]
    return (
        f"(instr(lower(COALESCE({name},'')),?)>0 OR instr(lower(COALESCE({address},'')),?)>0)",
        [person.text, person.text],
    )


def _sender_clause(person: PersonFilter | None, owners: list[str]) -> tuple[str, list[Any]]:
    if person is None:
        return "", []
    clause, values = _person_match("m.sender_name", "m.sender_address", person, owners)
    return (f"NOT {clause}" if person.negate else clause), values


def _recipient_clause(
    kinds: tuple[str, ...], person: PersonFilter | None, owners: list[str]
) -> tuple[str, list[Any]]:
    """kinds(받는 사람 to·참조 cc) 칸의 사람 중 하나라도 맞음. 제외(!)는 그 칸에 그런 사람이 아무도 없음."""
    if person is None:
        return "", []
    match, values = _person_match("r.name", "r.address", person, owners)
    marks = ",".join("?" for _ in kinds)
    clause = f"EXISTS(SELECT 1 FROM recipient r WHERE r.mail_id=m.id AND r.kind IN ({marks}) AND {match})"  # noqa: S608
    return (f"NOT {clause}" if person.negate else clause), [*kinds, *values]


def _received_clause(person: PersonFilter | None, owners: list[str]) -> tuple[str, list[Any]]:
    """recipient 조건. me는 받은 메일 전부(내가 보내지 않은 메일)이고 그 밖에는 받는 사람·참조의 사람이다.

    배포 목록·숨은 참조로 받은 메일에는 내 주소가 없으므로 me는 받는 사람 칸이 아니라 보낸 사람으로 판정한다.
    """
    # 내 주소가 없으면 다른 사람 조건과 같이 me는 일치하지 않고 !me는 모두 일치한다.
    if person is None or not person.me or not owners:
        return _recipient_clause(("to", "cc"), person, owners)
    sent, values = _person_match("m.sender_name", "m.sender_address", person, owners)
    return (sent if person.negate else f"NOT {sent}"), values


def _domain_clause(
    domains: Sequence[str], sender: PersonFilter | None, recipient: PersonFilter | None
) -> tuple[str, list[Any]]:
    """보낸 메일(sender=me)은 받는 사람·참조 도메인, 받은 메일(recipient=me)은 보낸 사람 도메인.

    그 밖에는 둘 중 하나가 맞으면 된다.
    """
    if not domains:
        return "", []
    values = [d.strip().lstrip("@").lower() for d in domains]
    marks = ",".join("?" for _ in values)
    by_sender = f"lower(substr(m.sender_address,instr(m.sender_address,'@')+1)) IN ({marks})"
    by_recipient = (
        "EXISTS(SELECT 1 FROM recipient r WHERE r.mail_id=m.id AND r.kind IN ('to','cc')"  # noqa: S608
        f" AND lower(substr(r.address,instr(r.address,'@')+1)) IN ({marks}))"
    )

    def is_me(person: PersonFilter | None, *, negate: bool) -> bool:
        return person is not None and person.me and person.negate == negate

    sent = is_me(sender, negate=False) or is_me(recipient, negate=True)
    received = is_me(recipient, negate=False) or is_me(sender, negate=True)
    if sent != received:
        return (by_recipient, values) if sent else (by_sender, values)
    return f"({by_sender} OR {by_recipient})", [*values, *values]


class QaReader:
    """요청 스레드가 소유한 연결을 쓰고, OKF 문서 머리는 요청 사이에서 공유한다."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        data_dir: Path,
        config: ConfigStore | None = None,
        *,
        filenames: FilenameLookup | None = None,
        people: PeopleLookup | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.conn, self.data_dir, self.filenames, self.people = conn, data_dir, filenames, people
        self.now = now
        self.config = config or default_config_store()
        self._okf_root = (data_dir / "okf").resolve()
        self.cte = (
            "WITH target AS NOT MATERIALIZED (SELECT i.*,s.state FROM ("  # noqa: S608 - 기능별 고정 SQL
            + mail_relation()
            + ") i JOIN ("
            + mailbox_states()
            + ") s ON s.mail_id=i.id"
            # 검색에서 시작일을 통과한 복원 근거는 번호로 다시 읽어 검증할 수 있어야 한다.
            + (
                " WHERE i.id IN (" + eligible_since(cutoff_literal(cutoff)) + ")"
                if (cutoff := load_cutoff(self.config))
                else ""
            )
            + ") "
        )

    def identity(self) -> Identity:
        value = owner_identity(self.conn, self.config)
        mine = next((r for a in value.addresses if (r := self.contact(a)) is not None), None)
        return Identity(
            value.addresses,
            value.names,
            org=(mine.org or "") if mine else "",
            dept=(mine.dept or "") if mine else "",
            title=(mine.title or "") if mine else "",
            work=load_profile(self.config).work,
        )

    def _where(self, query: MailQuery) -> tuple[str, list[Any]]:
        where, args = mailbox_filter(
            folders=tuple(int(folder) for folder in query.folders),
            start=_boundary(query.date_from),
            end=_boundary(query.date_to, end=True),
            sender="",
            participant="",
            has_attachment=query.has_attachment is True,
            q="",
        )
        if query.has_attachment is False:
            where += " AND m.has_attachments=0"
        if query.state is not None:
            where += " AND m.state=?"
            args.append(query.state)
        sender, recipient, cc, to = (
            parse_person(v) for v in (query.sender, query.recipient, query.cc, query.to)
        )
        if any(p and p.me for p in (sender, recipient, cc, to)):
            owners = [a.lower() for a in self.identity().addresses]
        else:
            owners = []
        for clause, values in (
            _sender_clause(sender, owners),
            _received_clause(recipient, owners),
            _recipient_clause(("cc",), cc, owners),
            _recipient_clause(("to",), to, owners),
            _domain_clause(query.domains, sender, recipient),
        ):
            if clause:
                where += " AND " + clause
                args.extend(values)
        if words := [w.lower() for w in query.subject if w]:
            where += " AND (" + " OR ".join("instr(lower(COALESCE(m.subject,'')),?)>0" for _ in words) + ")"
            args.extend(words)
        ids = []
        if query.mail_ids:
            ids.append("m.id IN (" + ",".join("?" for _ in query.mail_ids) + ")")
            args.extend(query.mail_ids)
        if query.thread_ids:
            ids.append("m.thread_id IN (" + ",".join("?" for _ in query.thread_ids) + ")")
            args.extend(query.thread_ids)
        if ids:
            where += " AND (" + " OR ".join(ids) + ")"
        return where, args

    def _row(self, row: sqlite3.Row) -> MailRow:
        return MailRow(
            row["id"],
            row["thread_id"],
            row["subject"] or "",
            row["sender_name"],
            row["sender_address"],
            row["sent_at"] if row["is_restored"] else row["time"],
            row["state"],
            bool(row["has_attachments"]),
            summary(self.conn, row["id"]),
        )

    def _select(self, where: str, args: Sequence[Any], tail: str = "") -> list[sqlite3.Row]:
        return self.conn.execute(
            self.cte + "SELECT m.* FROM target m WHERE " + where + tail,  # noqa: S608 - 고정 SQL, 값 바인딩
            args,
        ).fetchall()

    def count_mails(self, query: MailQuery) -> int:
        where, args = self._where(query)
        return int(
            self.conn.execute(
                self.cte + "SELECT COUNT(*) FROM target m WHERE " + where,  # noqa: S608 - 고정 SQL, 값 바인딩
                args,
            ).fetchone()[0]
        )

    def list_mails(
        self, query: MailQuery, *, newest_first: bool = True, limit: int = 20, offset: int = 0
    ) -> list[MailRow]:
        where, args = self._where(query)
        order = "DESC" if newest_first else "ASC"
        args.extend((max(0, min(limit, 50)), max(0, offset)))
        return [
            self._row(r)
            for r in self._select(where, args, f" ORDER BY m.time {order},m.id {order} LIMIT ? OFFSET ?")
        ]

    def mail_ids_matching(self, query: MailQuery) -> frozenset[int]:
        where, args = self._where(query)
        return frozenset(
            row[0]
            for row in self.conn.execute(
                self.cte + "SELECT m.id FROM target m WHERE " + where,  # noqa: S608 - 고정 SQL, 값 바인딩
                args,
            )
        )

    def mail_details(self, mail_ids: Sequence[int]) -> dict[int, MailDetails]:
        result: dict[int, MailDetails] = {}
        for mid in dict.fromkeys(mail_ids):
            if not self._select("m.id=?", (mid,)):
                continue
            people = self.conn.execute(
                "SELECT kind,name,address FROM recipient"
                " WHERE mail_id=? AND kind IN ('to','cc') ORDER BY seq",
                (mid,),
            ).fetchall()
            files = self.conn.execute(
                "SELECT filename FROM attachment WHERE mail_id=? AND NOT is_inline AND filename IS NOT NULL"
                " ORDER BY ordinal",
                (mid,),
            ).fetchall()
            result[mid] = MailDetails(
                to=tuple((r["name"], r["address"]) for r in people if r["kind"] == "to"),
                cc=tuple((r["name"], r["address"]) for r in people if r["kind"] == "cc"),
                attachments=tuple(r["filename"] for r in files),
            )
        return result

    def group_mails(self, query: MailQuery, by: str) -> list[MailGroup]:
        where, args = self._where(query)
        key = {
            "sender": "lower(COALESCE(m.sender_address,''))",
            "sender_domain": "lower(substr(m.sender_address,instr(m.sender_address,'@')+1))",
            "date": "date(m.time,'localtime')",
        }[by]
        if by != "sender":
            order = "key" if by == "date" else "n DESC,key"
            rows = self.conn.execute(
                self.cte + f"SELECT {key} AS key,COUNT(*) AS n FROM target m"  # noqa: S608 - 고정 SQL, 값 바인딩
                f" WHERE {where} GROUP BY key ORDER BY {order}",
                args,
            ).fetchall()
            return [MailGroup(r["key"] or "", int(r["n"])) for r in rows]
        # 보낸 사람별이면 그 주소로 가장 많이 쓴 이름을 함께 보인다.
        rows = self.conn.execute(
            self.cte + f"SELECT {key} AS key,m.sender_name AS name,COUNT(*) AS n FROM target m"  # noqa: S608
            f" WHERE {where} GROUP BY key,m.sender_name",
            args,
        ).fetchall()
        counts: dict[str, int] = {}
        names: dict[str, tuple[int, str]] = {}
        for r in rows:
            address, n = r["key"] or "", int(r["n"])
            counts[address] = counts.get(address, 0) + n
            best = names.get(address)
            if r["name"] and (best is None or (-n, r["name"]) < (-best[0], best[1])):
                names[address] = (n, r["name"])
        ordered = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
        return [MailGroup(a, n, names[a][1] if a in names else None) for a, n in ordered]

    def rows(self, mail_ids: Sequence[int]) -> list[MailRow]:
        # 가변 길이 IN을 만들지 않아 SQLite 변수 개수 한도와 입력 중복에 영향받지 않는다.
        result = []
        for mid in dict.fromkeys(mail_ids):
            if rows := self._select("m.id=?", (mid,)):
                result.append(self._row(rows[0]))
        return result

    def mails_with_attachment(
        self, name: str, *, newest_first: bool = False, limit: int = 20
    ) -> AttachmentMatches:
        """① 부분 일치, ② 없으면 이름 색인 키워드, ③ 그래도 없으면 비슷한 이름 5개(의미 검색 준비 때만)."""
        tiers: list[tuple[str, Callable[[], tuple[dict[int, list[str]], dict[str, str]]]]] = [
            (
                "substring",
                lambda: (attachment_matches(self.conn, name), attachment_hashes_matching(self.conn, name)),
            )
        ]
        if self.filenames is not None:
            names = self.filenames
            tiers += [
                ("keyword", lambda: self._named(names.keyword(name))),
                ("similar", lambda: self._named(names.similar(name, limit=5))),
            ]
        for match, find in tiers:
            matches, hashes = find()
            rows = sorted(
                self.rows(list(matches)), key=lambda r: (r.date or "", r.mail_id), reverse=newest_first
            )
            if rows:
                found = tuple((r, tuple(matches[r.mail_id])) for r in rows[: max(0, min(limit, 50))])
                return AttachmentMatches(found, match, self._attachment_files(found, hashes))
        return AttachmentMatches()

    def _first_file_mail(self, digest: str) -> MailRow | None:
        candidates = []
        for mid in mails_with_blob(self.conn, digest):
            if not any(h == digest for h, _ in attachment_hashes(self.conn, mid)):
                continue
            candidates.extend(self._select("m.id=?", (mid,)))
        if not candidates:
            return None
        first = min(candidates, key=lambda r: (r["sent_at"] or r["time"] or "", r["id"]))
        return replace(self._row(first), date=first["sent_at"] or first["time"])

    def file_versions(self, blob_hash: str) -> tuple[FileVersion, ...]:
        versions = doc_versions(self.conn, blob_hash)
        result = []
        for version in versions:
            first = self.rows([int(version["first_mail_id"])])
            if not first:
                continue
            name = next(
                (
                    name
                    for digest, name in attachment_hashes(self.conn, first[0].mail_id)
                    if digest == version["blob_hash"]
                ),
                "",
            )
            result.append(
                FileVersion(
                    version["blob_hash"],
                    name,
                    int(version["ordinal"]),
                    len(versions),
                    bool(version["is_latest"]),
                    replace(first[0], date=version["first_sent_at"]),
                )
            )
        return tuple(result)

    def _attachment_files(
        self, found: tuple[tuple[MailRow, tuple[str, ...]], ...], hashes: dict[str, str]
    ) -> tuple[AttachmentFile, ...]:
        # 이름이 맞은 해시는 이름을 바꾸거나 이름 없이 다시 첨부한 메일에서도 묶는다.
        grouped: dict[str, list[MailRow]] = {}
        names: dict[str, str] = {}
        for row, _ in found:
            for digest, name in attachment_hashes(self.conn, row.mail_id):
                if digest in hashes:
                    mails = grouped.setdefault(digest, [])
                    if row not in mails:
                        mails.append(row)
                    names.setdefault(digest, name)
        result = []
        for digest, mails in grouped.items():
            first = self._first_file_mail(digest)
            if first is None:
                continue
            versions = self.file_versions(digest)
            version = next((v for v in versions if v.blob_hash == digest), None)
            result.append(
                AttachmentFile(
                    digest,
                    names[digest] or hashes[digest],
                    first,
                    tuple(mails),
                    version,
                    tuple(v for v in versions if v.blob_hash != digest),
                )
            )
        return tuple(result)

    def _named(self, keys: Sequence[str]) -> tuple[dict[int, list[str]], dict[str, str]]:
        wanted = set(keys)
        matches = (
            attachments_named(self.conn, lambda filename: filename_key(filename) in wanted) if wanted else {}
        )
        hashes = {
            digest: name
            for mid in matches
            for digest, name in attachment_hashes(self.conn, mid)
            if filename_key(name) in wanted
        }
        return matches, hashes

    def period_threads(
        self,
        date_from: str,
        date_to: str,
        *,
        include_record_only: bool = False,
        candidates: int = 40,
        keywords: Sequence[str] = (),
    ) -> PeriodThreads:
        """기간 안 메일을 스레드로 묶는다. 스레드가 없는 메일은 혼자 한 묶음이다.

        keywords가 있으면 기간 안 메일의 제목·새 본문에 하나라도 든 스레드만 남긴다. 맞는 스레드가
        없으면 거르지 않고 keyword_hits=0으로 알린다.
        """
        where, args = self._where(MailQuery(date_from=date_from, date_to=date_to))
        owners = [a.lower() for a in self.identity().addresses] or [""]
        marks = ",".join("?" for _ in owners)
        keys = [k.casefold() for k in keywords if k.strip()][:8]
        hit = " OR ".join(
            "instr(lower(COALESCE(m.subject,'')),?)>0 OR instr(lower(COALESCE(b.new_body_md,'')),?)>0"
            for _ in keys
        )
        # 자리표시와 고정 글만 이어 붙이고 값은 바인딩한다.
        to_me = (
            "EXISTS(SELECT 1 FROM recipient r WHERE r.mail_id=m.id AND r.kind='to' AND lower(r.address) IN ("
        )
        head = "SELECT m.id,m.thread_id,m.time,m.state," + to_me + marks + ")) AS to_me,"
        head += "(" + (hit or "0") + ") AS hit FROM target m LEFT JOIN mail_body b ON b.mail_id=m.id WHERE "
        sql = self.cte + head
        values = [*owners, *(k for k in keys for _ in range(2)), *args]
        rows = self.conn.execute(sql + where + " ORDER BY m.time,m.id", values).fetchall()
        groups: dict[int, list[sqlite3.Row]] = {}
        for row in rows:
            key = row["thread_id"] if row["thread_id"] is not None else -row["id"]
            groups.setdefault(key, []).append(row)
        threads: list[tuple[PeriodThread, bool]] = []
        record_only = 0
        for members in groups.values():
            indexed = sum(r["state"] == "indexed" for r in members)
            if not indexed and not include_record_only:
                record_only += 1
                continue
            thread = PeriodThread(
                members[0]["thread_id"],
                tuple(int(r["id"]) for r in members),
                indexed,
                sum(bool(r["to_me"]) for r in members),
                members[-1]["time"],
            )
            threads.append((thread, any(r["hit"] for r in members)))
        keyword_hits = sum(matched for _, matched in threads) if keys else None
        kept = [t for t, matched in threads if matched or not keyword_hits]
        kept.sort(key=lambda t: (t.indexed + 2 * t.to_me, t.last_date or ""), reverse=True)
        return PeriodThreads(tuple(kept[: max(0, candidates)]), len(kept), record_only, keyword_hits)

    def mention_domains(
        self, tokens: Sequence[str], *, exclude: Sequence[str] = (), limit: int = 5
    ) -> list[tuple[str, int]]:
        keys = [t.casefold() for t in tokens if t.strip()][:8]
        if not keys:
            return []
        clause = " AND ".join(
            "(instr(lower(COALESCE(m.subject,'')),?)>0 OR instr(lower(COALESCE(b.new_body_md,'')),?)>0)"
            for _ in keys
        )
        values = [k for k in keys for _ in range(2)]
        skip = {d.lower() for d in exclude}
        counts: dict[str, set[int]] = {}
        rows = self.conn.execute(
            self.cte  # noqa: S608 - 고정 SQL, 값 바인딩
            + "SELECT m.id,m.sender_address AS address FROM target m JOIN mail_body b ON b.mail_id=m.id"
            " WHERE " + clause + " UNION ALL SELECT m.id,r.address FROM target m"
            " JOIN mail_body b ON b.mail_id=m.id JOIN recipient r ON r.mail_id=m.id AND r.kind IN ('to','cc')"
            " WHERE " + clause,
            [*values, *values],
        )
        for mid, address in rows:
            domain = str(address or "").rpartition("@")[2].lower()
            if domain and domain not in skip:
                counts.setdefault(domain, set()).add(int(mid))
        ranked = sorted(counts.items(), key=lambda kv: (-len(kv[1]), kv[0]))
        return [(domain, len(mails)) for domain, mails in ranked[:limit]]

    def contacts(
        self, query: str, limit: int, *, exclude: Sequence[str] = ()
    ) -> tuple[list[ContactRecord], int]:
        text = " ".join(query.split())
        tokens = query_tokens(text)
        if not tokens:
            return [], 0
        skip = {a.lower() for a in exclude}
        book = {
            str(address): tuple(json.loads(names or "[]"))
            for address, names in self.conn.execute("SELECT address,names FROM contact")
        }

        def personal(name: str) -> str:
            # 표시 이름의 첫 낱말이 사람 이름이다("박지훈 책임매니저").
            # 부서처럼 끝나면("PE팀 전체") 배포 목록이라 이름 일치로 보지 않는다.
            first = name.split()[0] if name.split() else ""
            return "" if is_department(first) else first.casefold()

        exact = [
            address
            for address, names in book.items()
            if text.casefold() == address
            or any(t in {n.casefold(), personal(n)} for n in names if n.strip() for t in tokens)
        ]
        if self.people is not None and self.people.ready():
            keyword, vector = self.people.keyword(text), self.people.similar(text)
        else:
            # 주소록 색인이 아직 없으면 이름·주소·서명 칸의 글자 포함으로 찾고, 맞은 낱말이 많은 순으로 둔다.
            scope = "EXISTS (SELECT 1 FROM target t WHERE t.id={})"
            entries = signature_entries(self.conn, scope, prefix=self.cte)
            texts = {
                # 예전 칸 값도 넣어 "과장"으로 물어도 지금은 책임매니저인 사람을 찾는다.
                address: " ".join(
                    [address, *names, *(v for f, _, _ in entries.get(address, []) for v in astuple(f) if v)]
                ).casefold()
                for address, names in book.items()
            }
            hits = {address: sum(t in value for t in tokens) for address, value in texts.items()}
            keyword = sorted((a for a, n in hits.items() if n), key=lambda a: (-hits[a], a))
            vector = []
        ranked = [a for a in merge_candidates(keyword, vector, exact) if a not in skip and self._in_scope(a)]
        return [r for a in ranked[:limit] if (r := self.contact(a)) is not None], len(ranked)

    def _in_scope(self, address: str) -> bool:
        return (
            self.conn.execute(
                self.cte  # noqa: S608 - 고정 SQL
                + "SELECT 1 FROM target m WHERE lower(m.sender_address)=?"
                " UNION ALL SELECT 1 FROM recipient r JOIN target m ON m.id=r.mail_id"
                " WHERE r.kind IN ('to','cc') AND lower(r.address)=? LIMIT 1",
                (address, address),
            ).fetchone()
            is not None
        )

    def contact(self, address: str) -> ContactRecord | None:
        address = address.strip().lower()
        row = self.conn.execute("SELECT names FROM contact WHERE address=?", (address,)).fetchone()
        if row is None or not self._in_scope(address):
            return None
        names = tuple(json.loads(row[0] or "[]"))
        scope = "EXISTS (SELECT 1 FROM target t WHERE t.id={})"
        entries = signature_entries(self.conn, scope, prefix=self.cte, addresses=[address])
        fields, evidence = contact_fields(entries.get(address, []), names)
        threads = self.conn.execute(
            self.cte  # noqa: S608 - 고정 SQL
            + "SELECT m.thread_id,COALESCE(t.title,''),COUNT(*) AS n,MAX(COALESCE(m.time,'')) AS at"
            " FROM target m JOIN thread t ON t.id=m.thread_id"
            " WHERE lower(m.sender_address)=? GROUP BY m.thread_id",
            (address,),
        ).fetchall()
        recent = max(threads, key=lambda r: (r[3], r[0]), default=None)
        busiest = next(
            (
                r
                # 보낸 수가 많은 순, 같으면 최근 순.
                for r in sorted(threads, key=lambda r: (r[2], r[3], r[0]), reverse=True)
                if recent is None or r[0] != recent[0]
            ),
            None,
        )
        return ContactRecord(
            address,
            names[0] if names else address.split("@")[0],
            fields.org,
            fields.dept,
            fields.title,
            evidence,
            (int(recent[0]), str(recent[1])) if recent else None,
            (int(busiest[0]), str(busiest[1])) if busiest else None,
            field_changes(entries.get(address, [])),
        )

    def thread_of(self, mail_id: int) -> list[MailRow]:
        initial = self.rows([mail_id])
        if not initial:
            return []
        tid = initial[0].thread_id
        if tid is None:
            return initial
        return self._thread_rows(tid)

    def _thread_rows(self, thread_id: int) -> list[MailRow]:
        return [
            self._row(r)
            for r in self._select("m.thread_id=?", (thread_id,), " ORDER BY COALESCE(m.sent_at,m.time),m.id")
        ]

    def thread_card(self, thread_id: int) -> ThreadCard | None:
        return self._thread_card(thread_id, self._thread_rows(thread_id))

    def _thread_card(self, thread_id: int, rows: Sequence[MailRow]) -> ThreadCard | None:
        value = thread_card(self.conn, thread_id) if rows else None
        if value is None:
            return None
        visible = {row.mail_id for row in rows}
        by_mail = {line[0]: line for line in value.lines}
        return ThreadCard(
            value.summary,
            tuple(by_mail[row.mail_id] for row in rows if row.mail_id in by_mail),
            tuple(CardItem(*item) for item in value.items if item[2] in visible),
            sum(row.state == "indexed" and row.mail_id not in by_mail for row in rows),
        )

    def thread_candidate(self, thread_id: int) -> RelatedThread | None:
        card_summary = thread_card_summary(self.conn, thread_id)
        if card_summary is None:
            return None
        row = self.conn.execute(
            self.cte  # noqa: S608 - 고정 SQL
            + "SELECT m.*,t.title,COUNT(*) OVER () AS mail_count,"
            " FIRST_VALUE(m.time) OVER (ORDER BY COALESCE(m.sent_at,m.time),m.id) AS first_date"
            " FROM target m JOIN thread t ON t.id=m.thread_id WHERE m.thread_id=?"
            " ORDER BY COALESCE(m.sent_at,m.time) DESC,m.id DESC LIMIT 1",
            (thread_id,),
        ).fetchone()
        if row is None:
            return None
        last = self._row(row)
        return RelatedThread(
            thread_id,
            row["title"] or last.subject,
            row["first_date"],
            row["mail_count"],
            last,
            "similar",
            card_summary,
        )

    def thread_status(self, mail_id: int) -> ThreadStatus | None:
        rows = self.thread_of(mail_id)
        if not rows:
            return None
        tid = rows[0].thread_id
        parents = thread_parents(self.conn, tid) if tid is not None else {}
        visible = {r.mail_id for r in rows}
        members = tuple(
            ThreadMember(r, parent if (parent := parents.get(r.mail_id)) in visible else None) for r in rows
        )
        people: dict[str, None] = {}
        for r in rows:
            people[r.sender_name or r.sender_address or ""] = None
            for _, name, address in recipients(self.conn, r.mail_id):
                people[name or address or ""] = None
        people.pop("", None)
        related = self._related(tid, rows) if tid is not None else ()
        card = self._thread_card(tid, rows) if tid is not None else None
        return ThreadStatus(members, tuple(people), related, card)

    def _related(self, tid: int, rows: Sequence[MailRow]) -> tuple[RelatedThread, ...]:
        """대상 메일이 있는 다른 스레드 중 대화 키·첨부·제목 낱말로 이어진 것(최대 5개)."""
        threads: dict[int, list[sqlite3.Row]] = {}
        for r in self.conn.execute(
            self.cte  # noqa: S608 - 고정 SQL
            + "SELECT m.id,m.thread_id,m.subject,m.time,COALESCE(m.sent_at,m.time) AS sent FROM target m"
            " WHERE m.thread_id IS NOT NULL AND m.thread_id!=? ORDER BY sent,m.id",
            (tid,),
        ):
            threads.setdefault(int(r["thread_id"]), []).append(r)
        conversation = set(conversation_threads(self.conn, tid))
        attached: set[int] = set()
        for digest in thread_attachment_blobs(self.conn, tid):
            if not image_info(self.conn, digest)[1]:
                attached.update(threads_with_blob(self.conn, digest))
        own = subject_tokens(rows[0].subject)
        candidates: list[tuple[str, str | None, int]] = []
        for other, mails in threads.items():
            if other in conversation:
                basis = "conversation"
            elif other in attached:
                basis = "attachment"
            elif subjects_related(own, subject_tokens(mails[0]["subject"] or "")):
                basis = "subject"
            else:
                continue
            candidates.append((basis, mails[-1]["sent"], other))
        result = []
        bases = {other: basis for basis, _, other in candidates}
        for other in rank_related(candidates):
            mails = threads[other]
            last = self.rows([int(mails[-1]["id"])])
            if last:
                result.append(
                    RelatedThread(
                        other, mails[0]["subject"] or "", mails[0]["sent"], len(mails), last[0], bases[other]
                    )
                )
        return tuple(result)

    def grep_targets(
        self,
        query: MailQuery,
        mail_ids: Sequence[int] | None = None,
        scope: str = "all",
        *,
        okf_path_matches: Callable[[str], bool] | None = None,
        thread_id: int | None = None,
    ) -> Iterator[GrepTarget]:
        targets: Iterator[tuple[int, str | None]]
        if mail_ids is not None and okf_path_matches is None and thread_id is None:
            rows = sorted(self.rows(mail_ids), key=lambda r: (r.date or "", r.mail_id), reverse=True)
            targets = ((r.mail_id, None) for r in rows)
        else:
            where, args = self._where(query)
            if thread_id is not None:
                where += " AND m.thread_id=?"
                args.append(thread_id)
            if mail_ids is not None:
                where += " AND m.id IN (SELECT value FROM json_each(?))"
                args.append(json.dumps(list(mail_ids)))
            selected = self._select(where, args, " ORDER BY m.time DESC,m.id DESC")
            targets = ((r["id"], self._mail_document_path(r) if okf_path_matches else None) for r in selected)
        want_body = scope in {"body", "all"}
        want_files = scope in {"attachments", "all"}
        for mid, mail_path in targets:
            keep_mail = okf_path_matches is None or (mail_path is not None and okf_path_matches(mail_path))
            paths: dict[int, str] = {}
            if not keep_mail:
                if want_files and mail_path:
                    paths = self._attachment_paths(mid, mail_path, okf_path_matches)
                if not paths:
                    continue
            mail = self.mail_text(mid)
            if mail is None:
                continue
            row = mail.row
            if want_body and keep_mail:
                yield GrepTarget(row, "mail", "mail_body", None, None, mail.body, okf_path=mail_path)
            if not want_files:
                continue
            if keep_mail and mail_path and mail.files:
                paths = self._attachment_paths(mid, mail_path)
            for ref in mail.files:
                file_path = paths.get(ref.attachment_id) if ref.attachment_id is not None else None
                path = file_path or mail_path
                if okf_path_matches and (path is None or not okf_path_matches(path)):
                    continue
                if ref.kind == "attachment" and ref.name:
                    yield GrepTarget(
                        row,
                        "attachment",
                        "file_name",
                        ref.attachment_id,
                        ref.blob_hash,
                        f"첨부 파일 이름: {ref.name}",
                        ref.name,
                        path,
                    )
                text = self.file_text(row.mail_id, ref.blob_hash)
                if text:
                    image = ref.kind == "image"
                    yield GrepTarget(
                        row,
                        "image" if image else "attachment",
                        "image_text" if image else "attachment_text",
                        ref.attachment_id,
                        ref.blob_hash,
                        text,
                        ref.name,
                        path,
                    )

    def sql_search(self, sql: str, *, limit: int = 50) -> SqlResult:
        path = self.conn.execute("PRAGMA database_list").fetchone()[2]
        conn = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, check_same_thread=False)
        try:
            for name, body in self._sql_views():
                # 질문용 표를 임시 표로 만든 뒤 그 표만 읽게 한다(사용자 CTE 이름으로 원 표를 읽지 못하게).
                conn.execute(f"CREATE TEMP TABLE {name} AS {body}")
            real = frozenset(
                str(r[0]).lower()
                for r in conn.execute("SELECT name FROM main.sqlite_master WHERE type IN ('table','view')")
            )
            conn.set_authorizer(
                _sql_authorizer(real | {"sqlite_master", "sqlite_temp_master", "sqlite_schema"})
            )
            deadline = clock.monotonic() + SQL_TIMEOUT_S
            conn.set_progress_handler(lambda: int(clock.monotonic() > deadline), 1000)
            try:
                cursor = conn.execute(sql)
                if cursor.description is None:
                    return SqlResult(error="SELECT 질의 하나만 쓸 수 있습니다")
                columns = tuple(str(d[0]) for d in cursor.description)
                rows: list[tuple[object, ...]] = []
                total = 0
                while batch := cursor.fetchmany(500):
                    total += len(batch)
                    rows.extend(tuple(_sql_value(v) for v in r) for r in batch[: max(0, limit - len(rows))])
                    if total >= SQL_MAX_ROWS:
                        break
            except sqlite3.DatabaseError as exc:
                message = str(exc)
                if "interrupted" in message:
                    return SqlResult(error=f"질의가 {SQL_TIMEOUT_S:g}초를 넘었습니다. 조건을 좁히세요")
                if "not authorized" in message or "prohibited" in message:
                    return SqlResult(error="mails·recipients·attachments 뷰만 SELECT로 볼 수 있습니다")
                return SqlResult(error=f"질의 오류: {message}")
            except (sqlite3.ProgrammingError, sqlite3.Warning, ValueError) as exc:
                return SqlResult(error=f"질의 오류: {exc}")
            return SqlResult(columns, tuple(rows), total)
        finally:
            conn.close()

    def _sql_views(self) -> list[tuple[str, str]]:
        mails = (
            self.cte + "SELECT m.id AS mail_id,m.thread_id,datetime(m.time,'localtime') AS date,"  # noqa: S608 - 고정 SQL(값 없음)
            "m.sender_name,m.sender_address,m.subject,"
            "(SELECT f.path FROM mail_copy c JOIN folder f ON f.id=c.folder_id"
            " WHERE c.mail_id=m.id ORDER BY f.path LIMIT 1) AS folder,"
            "m.has_attachments AS has_attachment,m.state FROM target m"
        )
        recipients = (
            "SELECT r.mail_id,r.kind,r.name,r.address FROM main.recipient r"
            " WHERE r.kind IN ('to','cc') AND r.mail_id IN (SELECT mail_id FROM temp.mails)"
        )
        attachments = (
            "SELECT a.mail_id,a.filename AS name,"
            "lower(CASE WHEN instr(a.filename,'.')>0"
            " THEN replace(a.filename,rtrim(a.filename,replace(a.filename,'.','')),'') ELSE '' END) AS ext,"
            "a.size,a.is_inline FROM main.attachment a WHERE a.mail_id IN (SELECT mail_id FROM temp.mails)"
        )
        return [("mails", mails), ("recipients", recipients), ("attachments", attachments)]

    def grep_mail(self, text: str, mail_ids: Sequence[int] | None = None, *, limit: int = 100) -> GrepResult:
        key = squash(text)
        if not key:
            return GrepResult()
        quotes_by_mail = quote_blocks(self.conn)
        if mail_ids is None:
            pattern = like_pattern(like_key(text))
            found = mails_with_text(self.conn, pattern)
            found.update(mid for mid, blocks in quotes_by_mail.items() if key in squash(quote_text(blocks)))
            for digest in blobs_with_text(self.conn, pattern) | blobs_with_interpretation(self.conn, pattern):
                found |= mails_with_blob(self.conn, digest)
            targets = sorted(self.rows(sorted(found)), key=lambda r: (r.date or "", r.mail_id), reverse=True)
        else:
            targets = sorted(self.rows(mail_ids), key=lambda r: (r.date or "", r.mail_id), reverse=True)
        hits: list[GrepHit] = []
        total = 0

        def add(hit: GrepHit) -> None:
            nonlocal total
            total += 1
            if len(hits) < limit:
                hits.append(hit)

        for row in targets[:GREP_MAILS]:
            new_body = body(self.conn, row.mail_id)
            quotes = quote_text(quotes_by_mail.get(row.mail_id, ()))
            for part, source in (("mail_body", new_body), ("quote", quotes)):
                for line in matching_lines(source, text):
                    add(GrepHit(row, "mail", part, None, None, source, line))
            for aid, filename, file_hash in attachment_names(self.conn, row.mail_id):
                if key in squash(filename):
                    label = f"첨부 파일 이름: {filename}"
                    add(GrepHit(row, "attachment", "file_name", aid, file_hash, label, label, filename))
            for ref in self._files(row.mail_id):
                content = self.file_text(row.mail_id, ref.blob_hash)
                if not content:
                    continue
                image = ref.kind == "image"
                for line in matching_lines(content, text):
                    add(
                        GrepHit(
                            row,
                            "image" if image else "attachment",
                            "image_text" if image else "attachment_text",
                            ref.attachment_id,
                            ref.blob_hash,
                            content,
                            line,
                            ref.name,
                        )
                    )
        return GrepResult(tuple(hits), total)

    def _files(self, mid: int) -> tuple[FileRef, ...]:
        result = []
        for digest, aid, name, image in files(self.conn, mid):
            registered_image, decorative = image_info(self.conn, digest)
            if decorative:
                continue
            image = image or registered_image
            description, interpreted = file_interpretation(self.conn, digest, image=image)
            text = interpreted if image else extracted_text(self.conn, digest) or interpreted
            result.append(
                FileRef(
                    digest,
                    aid,
                    name,
                    "image" if image else "attachment",
                    bool(text or description),
                    description or None,
                )
            )
        return tuple(result)

    def mail_text(self, mail_id: int) -> MailText | None:
        rows = self.rows([mail_id])
        if not rows:
            return None
        new_body = body(self.conn, mail_id)
        quotes = quote_text(quote_blocks(self.conn, mail_id).get(mail_id, ()))
        text = new_body
        if quotes:
            text = "\n\n".join(filter(None, (new_body.rstrip(), f"{QUOTE_LABEL}\n{quotes}")))
        return MailText(
            rows[0],
            recipients(self.conn, mail_id),
            text,
            self._files(mail_id),
            new_body=new_body if quotes else None,
        )

    def file_text(self, mail_id: int, blob_hash: str) -> str | None:
        if not self.rows([mail_id]):
            return None
        ref = next((f for f in self._files(mail_id) if f.blob_hash == blob_hash), None)
        if ref is None:
            return None
        image = ref.kind == "image"
        description, interpreted = file_interpretation(self.conn, blob_hash, image=image)
        if image:
            return "\n".join(part for part in (description, interpreted) if part)
        return extracted_text(self.conn, blob_hash) or interpreted or description

    def content_images(self, mail_id: int) -> list[FileRef]:
        if not self.rows([mail_id]):
            return []
        return [f for f in self._files(mail_id) if f.kind == "image"]

    def image_png(self, mail_id: int, blob_hash: str) -> bytes | None:
        if not any(f.blob_hash == blob_hash for f in self.content_images(mail_id)):
            return None
        try:
            return to_png(BlobStore(self.data_dir / BLOB_DIR).read(blob_hash))
        except (OSError, ValueError):
            # 원본이 없거나 그림으로 열리지 않으면 이 이미지만 확인하지 못한다.
            return None

    def unreplied_candidates(self, *, days: int = 30, limit: int = 60) -> list[UnrepliedCandidate]:
        identity = self.identity()
        if not identity.addresses or limit <= 0:
            return []
        since = (self.now().astimezone(UTC) - timedelta(days=days)).isoformat().replace("+00:00", "Z")
        matches = self._select(
            "m.state='indexed' AND m.is_restored=0 AND m.time>=?", (since,), " ORDER BY m.time DESC,m.id DESC"
        )
        result = []
        for row in matches:
            mid = row["id"]
            sender = (row["sender_address"] or "").lower()
            if sender in identity.addresses or is_noreply(sender) or has_auto_marker(self.conn, mid):
                continue
            people = recipients(self.conn, mid)
            if not any((address or "").lower() in identity.addresses for _, _, address in people):
                continue
            text = body(self.conn, mid)
            to = tuple(address or "" for kind, _, address in people if kind == "to")
            if not addressed(text, to, identity.addresses, identity.names):
                continue
            if replied_after(self.conn, mid, identity.addresses):
                continue
            result.append(UnrepliedCandidate(self._row(row), text[:1500]))
            if len(result) >= min(limit, 60):
                break
        return result

    @staticmethod
    def _mail_document_path(row: sqlite3.Row) -> str:
        return mail_document_path(row["id"], row["sent_at"] or row["time"] or row["created_at"])

    def okf_mail_path(self, mail_id: int, blob_hash: str | None = None) -> str | None:
        rows = self._select("m.id=?", (mail_id,))
        if not rows:
            return None
        path = self._mail_document_path(rows[0])
        if blob_hash is not None:
            for number, item in enumerate(listed_attachments(self.conn, mail_id), 1):
                if item["blob_hash"] == blob_hash:
                    file = f"{path[:-3]}.a{number}.md"
                    if self._okf_file(file) is not None:
                        return file
        return path

    def _okf_file(self, path: str) -> Path | None:
        relative = safe_okf_path(path)
        if relative is None:
            return None
        try:
            candidate = (self._okf_root / relative).resolve(strict=True)
            actual = candidate.relative_to(self._okf_root).as_posix()
            if safe_okf_path(actual) and actual.casefold() == relative.casefold() and candidate.is_file():
                return candidate
        except (OSError, RuntimeError, ValueError):
            pass
        return None

    def _okf_header(self, file: Path) -> Mapping[str, Any]:
        # 같은 파일의 캐시 확인과 갱신을 묶어, 동시 요청에서도 파싱은 한 번만 한다.
        with _OKF_HEADERS_LOCK:
            headers = _OKF_HEADERS.setdefault(self._okf_root, {})
            try:
                stat = file.stat()
                cached = headers.get(file)
                if cached is not None and cached[:2] == (stat.st_mtime_ns, stat.st_size):
                    return cached[2]
                with file.open(encoding="utf-8") as stream:
                    starts = stream.readline().rstrip() == "---"
                    header = []
                    if starts:
                        for line in stream:
                            if line.rstrip() == "---":
                                break
                            header.append(line)
                        else:
                            header.clear()
                parsed = YAML(typ="safe").load("".join(header)) if header else None
            except (OSError, UnicodeError, YAMLError, ValueError):
                return {}
            result = parsed if isinstance(parsed, dict) else {}
            headers[file] = (stat.st_mtime_ns, stat.st_size, result)
            return result

    @staticmethod
    def _okf_owner(path: str, info: Mapping[str, Any]) -> int | None:
        match = MAIL_DOCUMENT.fullmatch(PurePosixPath(path).name)
        if match is None:
            return None
        if match[2] is None:
            owner = info.get("mail_id")
            return owner if type(owner) is int and 1 <= owner < 2**63 and owner == int(match[1]) else None
        owner_link = info.get("mail")
        if not isinstance(owner_link, str):
            return None
        owner_path = safe_okf_path(okf_link(path, owner_link))
        if owner_path is None or not owner_path.startswith("mails/"):
            return None
        parent = MAIL_DOCUMENT.fullmatch(PurePosixPath(owner_path).name)
        mid = int(parent[1]) if parent and parent[2] is None else 0
        return mid if 1 <= mid < 2**63 else None

    def _attachment_paths(
        self, mid: int, mail_path: str, matches: Callable[[str], bool] | None = None
    ) -> dict[int, str]:
        paths = {}
        for number, attachment in enumerate(listed_attachments(self.conn, mid), 1):
            path = f"{mail_path[:-3]}.a{number}.md"
            if (matches is None or matches(path)) and self._okf_file(path) is not None:
                paths[attachment["id"]] = path
        return paths

    def okf_source(self, path: str) -> tuple[int, str | None] | None:
        safe = safe_okf_path(path)
        document = mail_document(safe) if safe is not None else None
        if document is None:
            return None
        mid, number = document
        canonical = self.okf_mail_path(mid)
        if canonical is None:
            return None
        if number is None:
            return mid, None
        relative = f"{canonical[:-3]}.a{number}.md"
        file = self._okf_file(relative)
        if file is None:
            return None
        info = self._okf_header(file)
        if self._okf_owner(relative, info) != mid:
            return None
        attachments = listed_attachments(self.conn, mid)
        file_link = info.get("file")
        if isinstance(file_link, str):
            stored = PurePosixPath(file_link).stem
            if re.fullmatch(r"[a-f0-9]{64}", stored):
                return (mid, stored) if any(a["blob_hash"] == stored for a in attachments) else None
        if number > len(attachments):
            return None
        item = attachments[number - 1]
        if not item["blob_hash"] or label(item["filename"] or "(unnamed)") != info.get("title"):
            return None
        return mid, item["blob_hash"]

    def okf_names(self, *, include_virtual: bool = False) -> tuple[OkfName, ...]:
        visible = self.conn.execute(
            self.cte  # noqa: S608 - 고정 SQL
            + "SELECT id,thread_id,subject,COALESCE(sent_at,time,created_at) AS date FROM target"
        )
        rows = visible.fetchall()
        dated = {row["id"]: (row["date"], row["thread_id"]) for row in rows}
        latest: dict[int, tuple[str, int]] = {}
        for mid, (date_value, tid) in dated.items():
            if tid is not None:
                latest[tid] = max(latest.get(tid, ("", 0)), (date_value, mid))
        names: list[OkfName] = []
        paths: set[Path] = set()
        for candidate in (*self._okf_root.glob("mails/*/*.md"), *self._okf_root.glob("threads/*.md")):
            relative = candidate.relative_to(self._okf_root).as_posix()
            if (file := self._okf_file(relative)) is None:
                continue
            paths.add(file)
            info = self._okf_header(file)
            title = info.get("title")
            kind = info.get("type")
            if not isinstance(title, str):
                continue
            date_hint = info.get("sent_at")
            if isinstance(date_hint, date):
                date_hint = date_hint.isoformat()
            if not isinstance(date_hint, str):
                date_hint = None
            if kind == "Thread" and relative.startswith("threads/"):
                tid = info.get("thread_id")
                if type(tid) is int and tid in latest:
                    date_value, mid = latest[tid]
                    names.append(OkfName(relative, "thread", title, date_hint or date_value, mid))
            elif kind in ("Mail", "AttachmentText") and relative.startswith("mails/"):
                mid = self._okf_owner(relative, info)
                if mid not in dated:
                    continue
                date_value, tid = dated[mid]
                link = info.get("thread")
                thread = safe_okf_path(okf_link(relative, link)) if isinstance(link, str) else None
                names.append(
                    OkfName(
                        relative,
                        "mail" if kind == "Mail" else "attachment",
                        title,
                        date_hint or date_value,
                        mid,
                        thread or thread_path(tid),
                    )
                )
        with _OKF_HEADERS_LOCK:
            headers = _OKF_HEADERS.get(self._okf_root)
            if headers is not None:
                for file in headers.keys() - paths:
                    # 다른 요청이 이 목록을 도는 중에 추가한 파일은 남긴다.
                    with suppress(OSError):
                        if not file.is_file():
                            del headers[file]
                if not headers:
                    del _OKF_HEADERS[self._okf_root]
        if include_virtual:
            mail_ids = {name.mail_id for name in names if name.type == "mail"}
            names.extend(
                OkfName(
                    mail_document_path(row["id"], row["date"]),
                    "mail",
                    row["subject"] or "",
                    row["date"],
                    row["id"],
                    thread_path(row["thread_id"]),
                )
                for row in rows
                if row["id"] not in mail_ids
            )
            for pattern in ("index.md", "mails/*/index.md", "threads/index.md", "threads/[0-9]*.md"):
                for candidate in self._okf_root.glob(pattern):
                    relative = candidate.relative_to(self._okf_root).as_posix()
                    if self._okf_file(relative) is not None:
                        names.append(OkfName(relative, "navigation", "", None))
        return tuple(names)

    def okf_read(self, path: str) -> str | None:
        file = self._okf_file(path)
        if file is None:
            return None
        try:
            if MAIL_DOCUMENT.fullmatch(file.name):
                mid = self._okf_owner(file.relative_to(self._okf_root).as_posix(), self._okf_header(file))
                if mid is None or not self._select("m.id=?", (mid,)):
                    return None
            if match := THREAD_DOCUMENT.fullmatch(file.name):
                tid = int(match[1])
                if not 1 <= tid < 2**63 or not self._select("m.thread_id=?", (tid,), " LIMIT 1"):
                    return None
            return file.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            return None

    def mailbox_filter(self, query: MailQuery) -> dict[str, object] | None:
        # 메일함 화면에 없는 조건이면 링크가 다른 수를 보이므로 만들지 않는다.
        sender, recipient, cc, to = (
            parse_person(v) for v in (query.sender, query.recipient, query.cc, query.to)
        )
        if (
            query.has_attachment is False
            or query.domains
            or query.subject
            or query.mail_ids
            or (sender is not None and (sender.me or sender.negate))
            # 받은 메일 전부·받는 사람 이름·제외는 메일함 화면에 같은 조건이 없다.
            or recipient is not None
            or any(p is not None and (p.negate or not p.me) for p in (to, cc))
            or (to is not None and cc is not None)
        ):
            return None
        result: dict[str, object] = {}
        for key, value in (
            ("from", query.date_from),
            ("to", query.date_to),
            ("sender", query.sender.strip() if sender is not None and query.sender else None),
            ("state", query.state),
        ):
            if value is not None:
                result[key] = value
        if query.folders:
            result["folder"] = list(query.folders)
        if query.has_attachment is not None:
            result["has_attachment"] = query.has_attachment
        if to is not None:
            result["recipient"] = "to_me"
        elif cc is not None:
            result["recipient"] = "cc_me"
        return result
