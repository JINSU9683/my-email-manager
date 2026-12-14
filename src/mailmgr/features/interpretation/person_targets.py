"""인물 상세 카드 대상과 자동 발신 판정(설계: design-docs/person-card-design.md 1절).

app 읽기 포트와 상세 카드 작업이 이 모듈의 규칙만 쓴다.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Collection

from mailmgr.core.config.start_date import cutoff_literal
from mailmgr.core.store.quote_links import ELIGIBLE_MAIL_STATE, MAIL_STAMP

AUTO_LOCAL_TOKENS = ("noreply", "no-reply", "donotreply", "mailer-daemon", "postmaster")


def _normalize_addresses(addresses: Collection[str]) -> frozenset[str]:
    return frozenset(a.strip().lower() for a in addresses if a and a.strip())


def _has_mail_status(conn: sqlite3.Connection) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type IN ('table','view') AND name='mail_status'"
    ).fetchone()
    return row is not None


def eligible_sent_from(conn: sqlite3.Connection, cutoff: str | None = None) -> tuple[str, str]:
    """대상 보낸 메일(등재·기록 전용, 복원 제외, 시작일 적용)의 (FROM 절, WHERE 조건)."""
    join = " JOIN mail_status s ON s.mail_id=m.id" if _has_mail_status(conn) else ""
    parts = ["m.is_restored=0", "m.sender_address IS NOT NULL", "trim(m.sender_address)<>''"]
    if join:
        parts.append(f"s.state IN {ELIGIBLE_MAIL_STATE}")
    if cutoff:
        parts.append(f"({MAIL_STAMP})>={cutoff_literal(cutoff)}")
    return "FROM mail m" + join, " AND ".join(parts)


def is_automatic_address(address: str) -> bool:
    """주소 앞부분에 자동 발신 표지가 있는지 본다."""
    local = (address or "").strip().lower().split("@")[0]
    return bool(local) and any(token in local for token in AUTO_LOCAL_TOKENS)


def automatic_addresses(
    conn: sqlite3.Connection,
    addresses: Collection[str],
    *,
    cutoff: str | None = None,
) -> set[str]:
    """후보 주소 중 자동 발신 주소(주소 패턴 또는 보낸 메일이 모두 기록 전용·제외) 집합."""
    normalized = _normalize_addresses(addresses)
    if not normalized:
        return set()
    auto = {addr for addr in normalized if is_automatic_address(addr)}
    rest = sorted(normalized - auto)
    if not rest or not _has_mail_status(conn):
        return auto
    marks = ",".join("?" for _ in rest)
    since = f" AND ({MAIL_STAMP})>={cutoff_literal(cutoff)}" if cutoff else ""
    rows = conn.execute(
        "SELECT lower(m.sender_address) AS addr,"  # noqa: S608 - 고정 SQL, 값 바인딩
        " COUNT(s.state) AS decided,"
        " SUM(CASE WHEN s.state='indexed' THEN 1 ELSE 0 END) AS indexed_n"
        " FROM mail m JOIN mail_status s ON s.mail_id=m.id"
        f" WHERE m.is_restored=0 AND lower(m.sender_address) IN ({marks}){since}"
        " GROUP BY lower(m.sender_address)",
        rest,
    ).fetchall()
    for row in rows:
        if int(row["decided"] or 0) > 0 and int(row["indexed_n"] or 0) == 0:
            auto.add(str(row["addr"]))
    return auto


def is_automatic(conn: sqlite3.Connection, address: str, *, cutoff: str | None = None) -> bool:
    """주소 하나가 자동 발신인지 판정한다."""
    addr = (address or "").strip().lower()
    if not addr:
        return False
    return addr in automatic_addresses(conn, (addr,), cutoff=cutoff)


def direct_counts(
    conn: sqlite3.Connection,
    my_addresses: frozenset[str],
    *,
    cutoff: str | None = None,
) -> dict[str, int]:
    """사람별 나에게 직접(To) 보낸 대상 메일 수. 내 주소가 비어 있으면 빈 사전."""
    mine = sorted(_normalize_addresses(my_addresses))
    if not mine:
        return {}
    from_sql, where_sql = eligible_sent_from(conn, cutoff)
    marks = ",".join("?" for _ in mine)
    rows = conn.execute(
        f"SELECT lower(m.sender_address) AS addr, COUNT(*) AS n {from_sql}"  # noqa: S608 - 고정 SQL
        f" WHERE {where_sql}"
        f" AND lower(m.sender_address) NOT IN ({marks})"
        " AND EXISTS ("
        "  SELECT 1 FROM recipient r"
        f"  WHERE r.mail_id=m.id AND r.kind='to' AND lower(r.address) IN ({marks})"
        " )"
        " GROUP BY lower(m.sender_address)",
        [*mine, *mine],
    ).fetchall()
    return {str(row["addr"]): int(row["n"]) for row in rows}


def detail_targets(
    conn: sqlite3.Connection,
    my_addresses: frozenset[str],
    min_direct: int,
    *,
    cutoff: str | None = None,
) -> list[str]:
    """상세 카드 대상 주소 목록(나에게 직접 min_direct통 이상, 자동 발신 제외). 직접 수 많은 순."""
    if min_direct < 1:
        min_direct = 1
    counts = direct_counts(conn, my_addresses, cutoff=cutoff)
    if not counts:
        return []
    known = {str(r[0]) for r in conn.execute("SELECT address FROM contact")}
    candidates = [addr for addr, n in counts.items() if n >= min_direct and addr in known]
    if not candidates:
        return []
    auto = automatic_addresses(conn, candidates, cutoff=cutoff)
    eligible = [addr for addr in candidates if addr not in auto]
    eligible.sort(key=lambda a: (-counts[a], a))
    return eligible
