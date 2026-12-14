"""기능이 공개한 미완료 조건을 조합한다. 각 기능의 표·입력 판 의미는 기능이 소유한다."""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from typing import Any

from mailmgr.core.file_skip import SkipRule
from mailmgr.core.store.quote_links import eligible_since
from mailmgr.features.attachments.office import office_pending
from mailmgr.features.attachments.service import extraction_pending
from mailmgr.features.ingestion.normalize import normalization_pending
from mailmgr.features.ingestion.okf import rendering_cleanup, rendering_pending
from mailmgr.features.search.service import indexing_cleanup, indexing_pending
from mailmgr.features.triage.service import triage_pending


def _scope(
    mail_ids: Sequence[int] | None = None,
    cutoff: str | None = None,
    *,
    skipped: frozenset[str] | None = None,
) -> tuple[str, tuple[Any, ...]]:
    normalize = normalization_pending()
    triage = triage_pending()
    downstream = [
        extraction_pending(skipped=skipped),
        office_pending(skipped=skipped),
        rendering_pending(),
        indexing_pending(),
    ]
    condition = "(" + normalize[0] + ") OR (" + triage[0] + ") OR (s.state!='excluded' AND ("
    condition += " OR ".join("(" + predicate + ")" for predicate, _ in downstream) + "))"
    cleanup = [rendering_cleanup(), indexing_cleanup()]
    condition += " OR (s.state='excluded' AND (" + " OR ".join("(" + p + ")" for p, _ in cleanup) + "))"
    sql = (
        " FROM mail m LEFT JOIN mail_status s ON s.mail_id=m.id"
        " WHERE (m.is_restored=0 OR s.state IN ('indexed','record_only')) AND (" + condition + ")"
    )
    args: tuple[Any, ...] = (
        *normalize[1],
        *triage[1],
        *(arg for _, values in [*downstream, *cleanup] for arg in values),
    )
    if cutoff is not None:
        # 실제 메일은 시작일 조건을 바로 적용하고, 복원 메일은 미완료 후보가 있을 때만
        # eligible_since를 본 조회 밖에서 한 번만 계산해 거른다(중첩 IN 하위 조회 회피).
        sql += (
            " AND ((m.is_restored=0 AND COALESCE(NULLIF(m.received_at,''),m.sent_at)>=?) OR m.is_restored=1)"
        )
        args = (*args, cutoff)
    if mail_ids is not None:
        sql += " AND m.id IN (" + ",".join("?" for _ in mail_ids) + ")"
        args = (*args, *mail_ids)
    return sql, args


def _eligible_restored_ids(conn: sqlite3.Connection, cutoff: str) -> set[int]:
    return {int(row[0]) for row in conn.execute(eligible_since("?"), (cutoff,))}


def pending_pipeline(
    conn: sqlite3.Connection,
    limit: int,
    cutoff: str | None = None,
    *,
    skip: SkipRule | None = None,
) -> list[int]:
    if limit <= 0:
        return []
    skipped = skip.skipped_hashes(conn) if skip is not None and skip.extensions else None
    scope, args = _scope(cutoff=cutoff, skipped=skipped)
    if cutoff is None:
        return [
            int(r[0])
            for r in conn.execute(
                "SELECT m.id" + scope + " ORDER BY COALESCE(m.received_at,m.sent_at) DESC,m.id DESC LIMIT ?",
                (*args, limit),
            )
        ]
    result: list[int] = []
    eligible: set[int] | None = None
    cursor = conn.execute(
        "SELECT m.id,m.is_restored" + scope + " ORDER BY COALESCE(m.received_at,m.sent_at) DESC,m.id DESC",
        args,
    )
    try:
        for mid, is_restored in cursor:
            mail_id = int(mid)
            if is_restored:
                if eligible is None:
                    eligible = _eligible_restored_ids(conn, cutoff)
                if mail_id not in eligible:
                    continue
            result.append(mail_id)
            if len(result) >= limit:
                break
    finally:
        cursor.close()
    return result


def pending_pipeline_count(
    conn: sqlite3.Connection,
    mail_ids: Sequence[int] | None = None,
    cutoff: str | None = None,
    *,
    skip: SkipRule | None = None,
) -> int:
    if mail_ids is not None and not mail_ids:
        return 0
    skipped = skip.skipped_hashes(conn) if skip is not None and skip.extensions else None
    scope, args = _scope(mail_ids, cutoff, skipped=skipped)
    if cutoff is None:
        return int(conn.execute("SELECT COUNT(*)" + scope, args).fetchone()[0])
    real_count = 0
    restored_ids: list[int] = []
    for mid, is_restored in conn.execute("SELECT m.id,m.is_restored" + scope, args):
        if is_restored:
            restored_ids.append(int(mid))
        else:
            real_count += 1
    if not restored_ids:
        return real_count
    eligible = _eligible_restored_ids(conn, cutoff)
    return real_count + sum(1 for mid in restored_ids if mid in eligible)
