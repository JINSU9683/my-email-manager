"""질문에 쓰는 규칙 추출 텍스트와 장식 이미지의 읽기 경계."""

from __future__ import annotations

import re
import sqlite3
import unicodedata
from collections.abc import Callable

from mailmgr.core.file_skip import SKIP_MARKER, SkipRule

QA_MEMBER_STATUS_LABELS: dict[str, str] = {
    "encrypted": "암호 걸림, 내용 확인 못 함",
    "too_large": "너무 큼",
    "failed": "열지 못함",
    "not_selected": "압축 안 처리 수 넘음",
    "nested": "안의 압축",
}


def doc_versions(conn: sqlite3.Connection, digest: str) -> list[sqlite3.Row]:
    """해시가 속한 계보의 모든 판. 계보 밖의 파일은 빈 목록이다."""
    return list(
        conn.execute(
            "SELECT blob_hash,label,ordinal,first_mail_id,first_sent_at,is_latest FROM doc_version"
            " WHERE family_id=(SELECT family_id FROM doc_version WHERE blob_hash=?) ORDER BY ordinal",
            (digest,),
        )
    )


def image_info(conn: sqlite3.Connection, digest: str) -> tuple[bool, bool]:
    """(이미지 등록 여부, 장식 여부)."""
    row = conn.execute("SELECT is_decorative FROM image WHERE blob_hash=?", (digest,)).fetchone()
    return row is not None, bool(row[0]) if row else False


def extracted_text(conn: sqlite3.Connection, digest: str, skip: SkipRule | None = None) -> str:
    if skip is not None and skip.hash_skipped(conn, digest):
        return SKIP_MARKER
    row = conn.execute(
        "SELECT text_md FROM attachment_text WHERE blob_hash=? AND status='done'", (digest,)
    ).fetchone()
    return str(row[0]) if row else ""


def archive_members_for_mail(conn: sqlite3.Connection, mid: int) -> list[sqlite3.Row]:
    """메일에 붙은 압축 첨부의 안 파일 목록(보이는 경로 포함)."""
    return list(
        conn.execute(
            "SELECT attachment_id, archive_hash, ordinal, path, display_path, member_hash, size, status"
            " FROM content_archive_member WHERE mail_id=? ORDER BY attachment_id, ordinal",
            (mid,),
        )
    )


def archive_member_status(conn: sqlite3.Connection, archive_hash: str, ordinal: int) -> sqlite3.Row | None:
    row: sqlite3.Row | None = conn.execute(
        "SELECT path, member_hash, status FROM archive_member WHERE archive_hash=? AND ordinal=?",
        (archive_hash, ordinal),
    ).fetchone()
    return row


def archive_member_hashes(conn: sqlite3.Connection, mid: int) -> list[tuple[str, str]]:
    return [
        (str(r[0]), str(r[1]))
        for r in conn.execute(
            "SELECT member_hash, display_path FROM content_archive_member"
            " WHERE mail_id=? AND member_hash IS NOT NULL ORDER BY attachment_id, ordinal",
            (mid,),
        )
    ]


def mails_with_archive_member(conn: sqlite3.Connection, digest: str) -> list[int]:
    return [
        int(r[0])
        for r in conn.execute(
            "SELECT DISTINCT mail_id FROM content_archive_member WHERE member_hash=?",
            (digest,),
        )
    ]


def archive_member_matches(
    conn: sqlite3.Connection, name: str
) -> tuple[dict[int, list[str]], dict[str, str]]:
    """압축 안 파일의 경로·보이는 경로로 부분 일치하는 메일과 해시."""
    key = "".join(unicodedata.normalize("NFC", name).casefold().split())
    if not key:
        return {}, {}
    pattern = "%" + re.sub(r"([!%_])", r"!\1", key) + "%"
    rows = conn.execute(
        "WITH hit AS (SELECT member_hash FROM content_archive_member WHERE member_hash IS NOT NULL"
        " AND (REPLACE(LOWER(path),' ','') LIKE ? ESCAPE '!'"
        " OR REPLACE(LOWER(display_path),' ','') LIKE ? ESCAPE '!'))"
        " SELECT mail_id, display_path, member_hash FROM content_archive_member"
        " WHERE REPLACE(LOWER(path),' ','') LIKE ? ESCAPE '!'"
        " OR REPLACE(LOWER(display_path),' ','') LIKE ? ESCAPE '!'"
        " OR member_hash IN (SELECT member_hash FROM hit)"
        " ORDER BY mail_id, attachment_id, ordinal",
        (pattern, pattern, pattern, pattern),
    ).fetchall()
    matches: dict[int, list[str]] = {}
    hashes: dict[str, str] = {}
    for mid, display_path, digest in rows:
        names = matches.setdefault(int(mid), [])
        if display_path and display_path not in names:
            names.append(str(display_path))
        if digest:
            hashes.setdefault(str(digest), str(display_path))
    return matches, hashes


def archive_members_named(
    conn: sqlite3.Connection, accept: Callable[[str], bool]
) -> tuple[dict[int, list[str]], dict[str, str]]:
    """압축 안 파일의 끝 이름·경로가 조건에 맞는 메일과 해시."""
    rows = conn.execute(
        "SELECT mail_id, path, display_path, member_hash FROM content_archive_member"
        " ORDER BY mail_id, attachment_id, ordinal"
    ).fetchall()

    def matched(path: str, display: str) -> bool:
        leaf = path.replace("\\", "/").rsplit("/", 1)[-1]
        return accept(leaf) or accept(path) or accept(display)

    hit = {str(r[3]) for r in rows if r[3] is not None and matched(str(r[1]), str(r[2]))}
    matches: dict[int, list[str]] = {}
    hashes: dict[str, str] = {}
    for mid, path, display, digest in rows:
        ok = matched(str(path), str(display))
        if not (ok or (digest is not None and str(digest) in hit)):
            continue
        names = matches.setdefault(int(mid), [])
        if display and str(display) not in names:
            names.append(str(display))
        if digest is not None:
            hashes.setdefault(str(digest), str(display))
    return matches, hashes
