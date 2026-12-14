"""첨부 확장자 거르기 규칙(첨부 확장자 거르기와 압축 파일 열기 설계 1절)."""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from mailmgr.core.config import ConfigStore

SKIP_SETTING = "attachments.skip_extensions"
SKIP_MARKER = "색인에서 뺀 형식"
EXT_RE = re.compile(r"^[a-z0-9]{1,10}$")


def normalize_extension(raw: str) -> str:
    """앞 점과 공백을 떼고 소문자로 정규화한다. 규칙에 맞지 않으면 ValueError."""
    cleaned = raw.strip().lstrip(".").lower()
    if not EXT_RE.fullmatch(cleaned):
        raise ValueError(f"확장자 형식이 올바르지 않습니다: {raw!r}")
    return cleaned


def normalize_extensions(values: Sequence[str]) -> list[str]:
    """확장자 목록을 검증·정규화해 중복 없이 정렬한다."""
    return sorted({normalize_extension(v) for v in values})


def extension_of(filename: str | None) -> str:
    """파일 이름(또는 경로)의 마지막 확장자(소문자). 확장자가 없으면 빈 문자열."""
    if not filename:
        return ""
    base = filename.replace("\\", "/").rsplit("/", 1)[-1].strip()
    if not base or "." not in base:
        return ""
    stem, ext = base.rsplit(".", 1)
    if not stem or not ext:
        return ""
    return ext.lower()


def _has_object(conn: sqlite3.Connection, name: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type IN ('table', 'view') AND name = ?",
            (name,),
        ).fetchone()
        is not None
    )


def _eligible_join(conn: sqlite3.Connection, alias: str) -> tuple[str, str]:
    if _has_object(conn, "mail_status"):
        return (
            f" JOIN mail_status ms ON ms.mail_id = {alias}.mail_id",
            "ms.state IN ('indexed', 'record_only')",
        )
    return "", "1=1"


@dataclass(frozen=True)
class SkipRule:
    extensions: frozenset[str] = frozenset()

    def name_skipped(self, filename: str | None) -> bool:
        """이름이 없으면 False. 마지막 확장자와 tar.gz 같은 복합 확장자를 둘 다 검사한다."""
        if not self.extensions or not filename:
            return False
        base = filename.replace("\\", "/").rsplit("/", 1)[-1].strip()
        if not base or "." not in base:
            return False
        parts = base.lower().split(".")
        last = parts[-1]
        if not last or not any(parts[:-1]):
            return False
        if last in self.extensions:
            return True
        return (
            len(parts) >= 3
            and bool(parts[-2])
            and any(parts[:-2])
            and f"{parts[-2]}.{last}" in self.extensions
        )

    def hash_skipped(self, conn: sqlite3.Connection, blob_hash: str) -> bool:
        """대상 메일 첨부 이름과 압축 안 경로 이름 모두가 뺀 확장자일 때만 True.

        이름이 하나도 없거나 본문 이미지(`content_body_image`)로 쓰이는 해시는 False.
        """
        if not self.extensions:
            return False
        if _has_object(conn, "content_body_image"):
            join_ms, cond_ms = _eligible_join(conn, "b")
            row = conn.execute(
                f"SELECT 1 FROM content_body_image b{join_ms}"  # noqa: S608
                f" WHERE {cond_ms} AND b.blob_hash = ? LIMIT 1",
                (blob_hash,),
            ).fetchone()
            if row is not None:
                return False

        names: list[str | None] = []
        if _has_object(conn, "content_attachment"):
            join_ms, cond_ms = _eligible_join(conn, "a")
            for row in conn.execute(
                f"SELECT a.filename FROM content_attachment a{join_ms}"  # noqa: S608
                f" WHERE {cond_ms} AND a.is_inline = 0 AND a.blob_hash = ?",
                (blob_hash,),
            ):
                names.append(row[0])
        if _has_object(conn, "content_archive_member"):
            join_ms, cond_ms = _eligible_join(conn, "m")
            for row in conn.execute(
                f"SELECT m.path FROM content_archive_member m{join_ms}"  # noqa: S608
                f" WHERE {cond_ms} AND m.member_hash = ?",
                (blob_hash,),
            ):
                names.append(row[0])

        if not names:
            return False
        return all(self.name_skipped(name) for name in names)

    def skipped_hashes(self, conn: sqlite3.Connection) -> frozenset[str]:
        """실행 시작 때 한 번 계산하는 뺀 해시 집합."""
        if not self.extensions:
            return frozenset()
        seen: set[str] = set()
        keep: set[str] = set()

        if _has_object(conn, "content_body_image"):
            join_ms, cond_ms = _eligible_join(conn, "b")
            for row in conn.execute(
                f"SELECT DISTINCT b.blob_hash FROM content_body_image b{join_ms}"  # noqa: S608
                f" WHERE {cond_ms}",
            ):
                keep.add(str(row[0]))

        if _has_object(conn, "content_attachment"):
            join_ms, cond_ms = _eligible_join(conn, "a")
            for digest, name in conn.execute(
                f"SELECT a.blob_hash, a.filename FROM content_attachment a{join_ms}"  # noqa: S608
                f" WHERE {cond_ms} AND a.is_inline = 0 AND a.blob_hash IS NOT NULL",
            ):
                h = str(digest)
                seen.add(h)
                if h not in keep and not self.name_skipped(name):
                    keep.add(h)

        if _has_object(conn, "content_archive_member"):
            join_ms, cond_ms = _eligible_join(conn, "m")
            for digest, path in conn.execute(
                f"SELECT m.member_hash, m.path FROM content_archive_member m{join_ms}"  # noqa: S608
                f" WHERE {cond_ms} AND m.member_hash IS NOT NULL",
            ):
                h = str(digest)
                seen.add(h)
                if h not in keep and not self.name_skipped(path):
                    keep.add(h)

        return frozenset(seen - keep)


EMPTY_SKIP = SkipRule()


def skip_rule(config: ConfigStore) -> SkipRule:
    """설정에서 확장자 거르기 규칙을 읽는다."""
    raw = config.get(SKIP_SETTING)
    if not raw:
        return SkipRule(frozenset())
    return SkipRule(frozenset(normalize_extensions(raw)))


def extension_counts(conn: sqlite3.Connection) -> dict[str, int]:
    """대상 메일 첨부와 압축 안 파일 경로의 확장자별 개수(확장자 없는 것은 빈 문자열)."""
    counts: dict[str, int] = {}
    if _has_object(conn, "content_attachment"):
        join_ms, cond_ms = _eligible_join(conn, "a")
        body_filter = (
            " AND NOT EXISTS (SELECT 1 FROM body_image bi"
            " WHERE bi.mail_id = a.mail_id AND bi.blob_hash = a.blob_hash)"
            if _has_object(conn, "body_image")
            else ""
        )
        for (name,) in conn.execute(
            f"SELECT a.filename FROM content_attachment a{join_ms}"  # noqa: S608
            f" WHERE {cond_ms} AND a.is_inline = 0 AND a.blob_hash IS NOT NULL{body_filter}",
        ):
            ext = extension_of(name)
            counts[ext] = counts.get(ext, 0) + 1

    if _has_object(conn, "content_archive_member"):
        join_ms, cond_ms = _eligible_join(conn, "m")
        for (path,) in conn.execute(
            f"SELECT m.path FROM content_archive_member m{join_ms}"  # noqa: S608
            f" WHERE {cond_ms}",
        ):
            ext = extension_of(path)
            counts[ext] = counts.get(ext, 0) + 1

    return dict(sorted(counts.items()))
