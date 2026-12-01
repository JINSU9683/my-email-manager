"""인용 진단의 다시 파싱 요청과 진행 상태(수집 설계 "인용 진단에서 다시 파싱").

요청은 빌드 큐에 `quote_reparse` 빌드(정규화 단계 하나)를 넣고 바로 돌아온다. 실행·일시정지·취소·실행권은
다른 빌드와 같다. 결과 수는 정규화 작업이 진행 위치와 함께 저장한다.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from typing import Any

from mailmgr.app.build.worker import QUOTE_REPARSE, enqueue
from mailmgr.core.store import Store
from mailmgr.features.ingestion.normalize import NORMALIZE
from mailmgr.features.ingestion.quote_failures import failing_mails

RESULT_KEYS = ("parsed", "fixed", "still", "errors")


class NothingToReparseError(LookupError):
    """지금 목록에 다시 파싱할 메일이 없다."""


def start_reparse(store: Store, mail_ids: Sequence[int] | None, missing: str | None) -> dict[str, Any]:
    """지금 복원 실패 목록(거른 결과)이나 그 안의 고른 메일을 다시 파싱하는 빌드를 넣는다.

    같은 종류가 대기·진행·일시정지 중이면 `BuildExistsError`를 낸다(enqueue가 한 트랜잭션에서 확인).
    """
    targets = failing_mails(store.writer, missing)
    if mail_ids is not None:
        chosen = set(mail_ids)
        targets = [mid for mid in targets if mid in chosen]
    if not targets:
        raise NothingToReparseError("다시 파싱할 메일이 없습니다")
    bid = enqueue(store, QUOTE_REPARSE, steps=[(NORMALIZE, {"reparse_mail_ids": targets})], exclusive=True)
    return {"id": bid, "mails": len(targets)}


def reparse_status(conn: sqlite3.Connection) -> dict[str, Any] | None:
    """마지막 다시 파싱 빌드의 상태·처리 수·대상 수·결과 수."""
    build = conn.execute(
        "SELECT id,state,pause_reason,error FROM build WHERE kind=? ORDER BY id DESC LIMIT 1",
        (QUOTE_REPARSE,),
    ).fetchone()
    if build is None:
        return None
    step = conn.execute(
        "SELECT s.params,c.cursor FROM build_step s LEFT JOIN job_checkpoint c ON c.job_id=s.job_id"
        " WHERE s.build_id=? ORDER BY s.seq LIMIT 1",
        (build["id"],),
    ).fetchone()
    total = len(json.loads(step["params"]).get("reparse_mail_ids", [])) if step else 0
    cursor = (json.loads(step["cursor"]) or {}) if step and step["cursor"] else {}
    return {
        "id": build["id"],
        "state": build["state"],
        "pause_reason": build["pause_reason"],
        "error": build["error"],
        "done": int(cursor.get("after", 0)),
        "total": total,
        "result": {key: int(cursor.get(key, 0)) for key in RESULT_KEYS},
    }
