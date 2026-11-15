"""기능 소유의 읽기 함수를 연결하는 질문용 읽기 어댑터."""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable, Sequence
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path, PureWindowsPath
from typing import Any, Protocol

from mailmgr.core.config import ConfigStore, default_config_store
from mailmgr.core.store import BlobStore
from mailmgr.core.store.db import BLOB_DIR
from mailmgr.features.attachments.qa_read import extracted_text, image_info
from mailmgr.features.ingestion.mailbox import mailbox_filter
from mailmgr.features.ingestion.qa_read import (
    attachment_matches,
    attachments_named,
    body,
    files,
    has_auto_marker,
    mail_relation,
    recipients,
    replied_after,
)
from mailmgr.features.interpretation.adapters.images import to_png
from mailmgr.features.interpretation.qa_read import file_interpretation, summary
from mailmgr.features.qa.domain.unreplied import addressed
from mailmgr.features.qa.ports import (
    AttachmentMatches,
    FileRef,
    Identity,
    MailQuery,
    MailRow,
    MailText,
    UnrepliedCandidate,
)
from mailmgr.features.search.domain.filenames import filename_key
from mailmgr.features.triage.domain.rules import is_noreply
from mailmgr.features.triage.mailbox import mailbox_states, owner_filter, owner_identity


def _boundary(value: str | None, *, end: bool = False) -> str | None:
    if value is None:
        return None
    day = date.fromisoformat(value) + timedelta(days=int(end))
    return datetime.combine(day, time.min).astimezone(UTC).isoformat().replace("+00:00", "Z")


class FilenameLookup(Protocol):
    """첨부 이름 색인에서 이름 키를 찾는다. 색인이 없거나 비면 빈 목록이다."""

    def keyword(self, name: str) -> list[str]: ...
    def similar(self, name: str, *, limit: int = 5) -> list[str]: ...


class QaReader:
    """요청 스레드가 소유한 연결을 사용한다. 조회 결과는 캐시하지 않는다."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        data_dir: Path,
        config: ConfigStore | None = None,
        *,
        filenames: FilenameLookup | None = None,
    ) -> None:
        self.conn, self.data_dir, self.filenames = conn, data_dir, filenames
        self.config = config or default_config_store()
        self.cte = (
            "WITH target AS NOT MATERIALIZED (SELECT i.*,s.state FROM ("  # noqa: S608 - 기능별 고정 SQL
            + mail_relation()
            + ") i JOIN ("
            + mailbox_states()
            + ") s ON s.mail_id=i.id) "
        )

    def identity(self) -> Identity:
        value = owner_identity(self.conn, self.config)
        return Identity(value.addresses, value.names)

    def _where(self, query: MailQuery) -> tuple[str, list[Any]]:
        where, args = mailbox_filter(
            folders=tuple(int(folder) for folder in query.folders),
            start=_boundary(query.date_from),
            end=_boundary(query.date_to, end=True),
            sender=query.sender or "",
            participant=query.participant or "",
            has_attachment=query.has_attachment is True,
            q="",
        )
        if query.has_attachment is False:
            where += " AND m.has_attachments=0"
        if query.state is not None:
            where += " AND m.state=?"
            args.append(query.state)
        if query.to_me is not None:
            clause, values = owner_filter(self.conn, query.to_me, self.config)
            where += " AND " + clause
            args.extend(values)
        return where, args

    def _row(self, row: sqlite3.Row) -> MailRow:
        return MailRow(
            row["id"],
            row["thread_id"],
            row["subject"] or "",
            row["sender_name"],
            row["sender_address"],
            row["time"],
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

    def list_mails(self, query: MailQuery, *, newest_first: bool = True, limit: int = 20) -> list[MailRow]:
        where, args = self._where(query)
        order = "DESC" if newest_first else "ASC"
        args.append(max(0, min(limit, 50)))
        return [
            self._row(r) for r in self._select(where, args, f" ORDER BY m.time {order},m.id {order} LIMIT ?")
        ]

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
        tiers: list[tuple[str, Callable[[], dict[int, list[str]]]]] = [
            ("substring", lambda: attachment_matches(self.conn, name))
        ]
        if self.filenames is not None:
            names = self.filenames
            tiers += [
                ("keyword", lambda: self._named(names.keyword(name))),
                ("similar", lambda: self._named(names.similar(name, limit=5))),
            ]
        for match, find in tiers:
            matches = find()
            rows = sorted(
                self.rows(list(matches)), key=lambda r: (r.date or "", r.mail_id), reverse=newest_first
            )
            if rows:
                return AttachmentMatches(
                    tuple((r, tuple(matches[r.mail_id])) for r in rows[: max(0, min(limit, 50))]), match
                )
        return AttachmentMatches()

    def _named(self, keys: Sequence[str]) -> dict[int, list[str]]:
        wanted = set(keys)
        return (
            attachments_named(self.conn, lambda filename: filename_key(filename) in wanted) if wanted else {}
        )

    def thread_of(self, mail_id: int) -> list[MailRow]:
        initial = self.rows([mail_id])
        if not initial:
            return []
        tid = initial[0].thread_id
        if tid is None:
            return initial
        return [
            self._row(r)
            for r in self._select("m.thread_id=?", (tid,), " ORDER BY COALESCE(m.sent_at,m.time),m.id")
        ]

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
        return MailText(
            rows[0], recipients(self.conn, mail_id), body(self.conn, mail_id), self._files(mail_id)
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
        since = (datetime.now(UTC) - timedelta(days=days)).isoformat().replace("+00:00", "Z")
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

    def okf_read(self, path: str) -> str | None:
        relative = Path(path.replace("\\", "/"))
        if relative.is_absolute() or PureWindowsPath(path).drive or ".." in relative.parts:
            return None
        if relative.suffix != ".md" or "files" in relative.parts:
            return None
        root = (self.data_dir / "okf").resolve()
        try:
            candidate = (root / relative).resolve()
            if not candidate.is_relative_to(root) or "files" in candidate.relative_to(root).parts:
                return None
            if (match := re.fullmatch(r"m-(\d+)(?:\.a\d+)?\.md", candidate.name)) and not self.rows(
                [int(match[1])]
            ):
                return None
            return candidate.read_text(encoding="utf-8")
        except (OSError, ValueError, UnicodeError):
            return None

    def mailbox_filter(self, query: MailQuery) -> dict[str, object] | None:
        if query.has_attachment is False:
            return None
        result: dict[str, object] = {}
        for key, value in (
            ("from", query.date_from),
            ("to", query.date_to),
            ("sender", query.sender),
            ("participant", query.participant),
            ("state", query.state),
        ):
            if value is not None:
                result[key] = value
        if query.folders:
            result["folder"] = list(query.folders)
        if query.has_attachment is not None:
            result["has_attachment"] = query.has_attachment
        if query.to_me is not None:
            result["recipient"] = "to_me" if query.to_me == "to" else "cc_me"
        return result
