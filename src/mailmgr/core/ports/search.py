"""검색 저장소 교체 경계. 결과는 API와 평가가 공유하는 메일 단위 계약이다."""

import sqlite3
from collections.abc import Callable, Collection, Mapping
from typing import Any, Protocol


class SearchPort(Protocol):
    def search(
        self,
        conn: sqlite3.Connection,
        question: str,
        *,
        filters: Mapping[str, object] | None = None,
        mail_ids: Collection[int] | None = None,
        previous_rewrite: Mapping[str, object] | None = None,
        page: int = 1,
        mode: str = "hybrid",
        rewrite: bool = True,
        rerank: bool = True,
        attachments: bool = True,
        evidence_chunks: int = 1,
        ready_wait: float = 2.0,
        check_cancel: Callable[[], None] | None = None,
    ) -> dict[str, Any]: ...
