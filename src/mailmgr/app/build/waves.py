"""기능이 공개한 미완료 조건을 조합한다. 각 기능의 표·입력 판 의미는 기능이 소유한다."""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from typing import Any

from mailmgr.core.store.quote_links import eligible_since
from mailmgr.features.attachments.office import office_pending
from mailmgr.features.attachments.service import extraction_pending
from mailmgr.features.ingestion.normalize import normalization_pending
from mailmgr.features.ingestion.okf import rendering_cleanup, rendering_pending
from mailmgr.features.search.service import indexing_cleanup, indexing_pending
from mailmgr.features.triage.service import triage_pending


def _scope(mail_ids: Sequence[int] | None = None, cutoff: str | None = None) -> tuple[str, tuple[Any, ...]]:
    normalize, triage, *downstream = [
        f()
        for f in (
            normalization_pending,
            triage_pending,
            extraction_pending,
            office_pending,
            rendering_pending,
            indexing_pending,
        )
    ]
    condition = "(" + normalize[0] + ") OR (" + triage[0] + ") OR (s.state!='excluded' AND ("
    condition += " OR ".join("(" + predicate + ")" for predicate, _ in downstream) + "))"
    cleanup = [rendering_cleanup(), indexing_cleanup()]
    condition += " OR (s.state='excluded' AND (" + " OR ".join("(" + p + ")" for p, _ in cleanup) + "))"
    sql = (
        " FROM mail m LEFT JOIN mail_status s ON s.mail_id=m.id"
        " WHERE (m.is_restored=0 OR s.state IN ('indexed','record_only')) AND (" + condition + ")"
    )
    args = (*normalize[1], *triage[1], *(arg for _, values in [*downstream, *cleanup] for arg in values))
    if cutoff is not None:
        # 가져오기 시작일을 통과한 실제 메일과 실려 온 복원 메일을 대상으로 삼는다.
        sql += (
            " AND ((m.is_restored=0 AND COALESCE(NULLIF(m.received_at,''),m.sent_at)>=?)"
            " OR (m.is_restored=1 AND m.id IN (" + eligible_since("?") + ")))"
        )
        args = (*args, cutoff, cutoff)
    if mail_ids is not None:
        sql += " AND m.id IN (" + ",".join("?" for _ in mail_ids) + ")"
        args = (*args, *mail_ids)
    return sql, args


def pending_pipeline(conn: sqlite3.Connection, limit: int, cutoff: str | None = None) -> list[int]:
    scope, args = _scope(cutoff=cutoff)
    return [
        int(r[0])
        for r in conn.execute(
            "SELECT m.id" + scope + " ORDER BY COALESCE(m.received_at,m.sent_at) DESC,m.id DESC LIMIT ?",
            (*args, limit),
        )
    ]


def pending_pipeline_count(
    conn: sqlite3.Connection, mail_ids: Sequence[int] | None = None, cutoff: str | None = None
) -> int:
    scope, args = _scope(mail_ids, cutoff)
    return int(conn.execute("SELECT COUNT(*)" + scope, args).fetchone()[0])
