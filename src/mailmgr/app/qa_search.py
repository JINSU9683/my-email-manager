"""검색 후보를 현재 원문의 근거 조각과 연결한다."""

import sqlite3
from collections.abc import Callable, Sequence
from typing import Any

from mailmgr.core.ports.search import SearchPort
from mailmgr.features.qa.ports import Candidate, QaReadPort, SearchOutcome
from mailmgr.features.search.domain.rules import clean_text
from mailmgr.features.search.quotes import quote_blocks, quote_text


class QaSearch:
    def __init__(self, conn: sqlite3.Connection, search: SearchPort, read: QaReadPort) -> None:
        self.conn, self.service, self.read = conn, search, read

    def search(
        self,
        query: str,
        *,
        variants: Sequence[str] = (),
        date_from: str | None = None,
        date_to: str | None = None,
        people: Sequence[str] = (),
        in_attachments: bool = True,
        limit: int = 8,
        ready_wait: float = 15.0,
        check_cancel: Callable[[], None] | None = None,
    ) -> SearchOutcome:
        check = check_cancel or (lambda: None)
        check()
        result = self.service.search(
            self.conn,
            query,
            previous_rewrite={"query": query, "variants": list(variants)},
            filters={"from": date_from, "to": date_to, "people": list(people)},
            mode="hybrid",
            rewrite=False,
            attachments=in_attachments,
            ready_wait=ready_wait,
            check_cancel=check_cancel,
        )
        candidates = []
        seen = set()
        for item in result["items"]:
            for hit in (item, *item.get("thread_matches", [])):
                check()
                mid = int(hit["mail_id"])
                if mid in seen:
                    continue
                candidate = self._candidate(mid, hit)
                if candidate is not None:
                    candidates.append(candidate)
                    seen.add(mid)
                if len(candidates) >= max(0, limit):
                    return SearchOutcome(
                        tuple(candidates[: max(0, limit)]), bool(result.get("skipped", {}).get("vector"))
                    )
        return SearchOutcome(tuple(candidates), bool(result.get("skipped", {}).get("vector")))

    def _candidate(self, mid: int, hit: dict[str, Any]) -> Candidate | None:
        mail = self.read.mail_text(mid)
        if mail is None:
            return None
        location = hit.get("location") or {}
        if location.get("stale"):
            return None
        kind = location.get("owner_kind", "mail")
        part = location.get("part", "mail_body")
        digest, aid = None, None
        if kind == "mail" and part == "quote":
            text = quote_text(quote_blocks(self.conn, mid).get(mid, ()))
        elif kind == "mail":
            text = clean_text(mail.body)
        else:
            digest = str(location.get("owner_key", ""))
            ref = next((f for f in mail.files if f.blob_hash == digest), None)
            if ref is None:
                return None
            aid = ref.attachment_id
            value = self.read.file_text(mid, digest)
            if not value:
                return None
            text = clean_text(value)
        start, end = location.get("start"), location.get("end")
        if isinstance(start, int) and isinstance(end, int):
            text = text[start:end]
        if not text:
            return None
        return Candidate(mail.row, kind, part, aid, digest, text)
