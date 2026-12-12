"""Thread merge decisions surfaced in the decisions view."""

from collections.abc import Callable
from contextlib import closing
from typing import Any, Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from mailmgr.app.build.worker import THREAD_MERGE_REFRESH, enqueue_steps
from mailmgr.core.store import Store
from mailmgr.features.ingestion.normalize import Normalizer


class Decision(BaseModel):
    action: Literal["approved", "rejected", "undone"]


def make_router(get_store: Callable[[], Store]) -> APIRouter:
    router = APIRouter(prefix="/api/thread-merges")

    @router.get("")
    def list_merges() -> dict[str, Any]:
        with closing(get_store().reader()) as conn:
            rows = conn.execute(
                "SELECT d.id,d.state,d.evidence_count,d.duplicate_count,"
                " a.title AS source_title,b.title AS representative_title,"
                " a.first_at AS source_date,b.first_at AS representative_date,"
                " (SELECT count(*) FROM thread_origin WHERE thread_id=a.id) AS source_count,"
                " (SELECT count(*) FROM thread_origin WHERE thread_id=b.id) AS representative_count,"
                " (SELECT min(o.mail_id) FROM thread_origin o JOIN mail m ON m.id=o.mail_id"
                "  WHERE o.thread_id=a.id AND m.is_restored=0) AS source_mail_id,"
                " (SELECT min(o.mail_id) FROM thread_origin o JOIN mail m ON m.id=o.mail_id"
                "  WHERE o.thread_id=b.id AND m.is_restored=0) AS representative_mail_id,"
                " (SELECT count(*) FROM merged_restoration WHERE merge_id=d.id) AS restored_count"
                " FROM thread_merge d JOIN thread a ON a.id=d.source_id"
                " JOIN thread b ON b.id=d.representative_id WHERE d.basis!='derived'"
                " AND d.state IN ('pending','approved') ORDER BY d.state DESC,d.changed_at DESC LIMIT 100"
            ).fetchall()
        return {"items": [dict(row) for row in rows]}

    @router.post("/{merge_id}")
    def decide_merge(merge_id: int, decision: Decision) -> dict[str, str]:
        base = get_store()
        try:
            with closing(Store(base.data_dir, config=base.config)) as store, store.batch() as conn:
                Normalizer(conn, store.blobs).decide_merge(merge_id, decision.action)
                if decision.action != "rejected":
                    enqueue_steps(
                        conn,
                        THREAD_MERGE_REFRESH,
                        [
                            ("triage.classify", {}),
                            ("interpretation.recent", {}),
                            ("ingestion.okf_render", {}),
                            ("search.index", {}),
                        ],
                        {},
                    )
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"status": "ok"}

    return router
