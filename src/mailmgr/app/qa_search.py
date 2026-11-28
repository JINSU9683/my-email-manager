"""검색 후보를 현재 원문의 근거 조각과 연결한다."""

import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import replace
from typing import Any

from mailmgr.app.qa_read import QaReader
from mailmgr.core.ports.search import SearchPort
from mailmgr.features.qa.ports import (
    Candidate,
    ChunkLocation,
    MailText,
    Passage,
    RelatedThread,
    SearchOutcome,
)
from mailmgr.features.search.domain.rules import clean_text
from mailmgr.features.search.query import nearest_thread_ids
from mailmgr.features.search.quotes import quote_blocks, quote_text


class QaSearch:
    def __init__(self, conn: sqlite3.Connection, search: SearchPort, read: QaReader) -> None:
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
        evidence_chunks: int = 1,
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
            evidence_chunks=evidence_chunks,
            ready_wait=ready_wait,
            check_cancel=check_cancel,
        )
        keyword_only = bool(result.get("skipped", {}).get("vector"))
        candidates = []
        seen = set()
        hits = [hit for item in result["items"] for hit in (item, *item.get("thread_matches", []))]
        # 접힌 스레드의 일반 자식이 다른 스레드의 정확 일치 메일을 앞지르지 않게 한다.
        hits.sort(key=lambda hit: hit.get("exact_identifier_rank", float("inf")))
        for hit in hits:
            check()
            mid = int(hit["mail_id"])
            if mid in seen:
                continue
            candidate = self._candidate(mid, hit)
            if candidate is not None:
                candidates.append(candidate)
                seen.add(mid)
            if len(candidates) >= max(0, limit):
                return SearchOutcome(tuple(candidates[: max(0, limit)]), keyword_only)
        return SearchOutcome(tuple(candidates), keyword_only)

    def similar_threads(
        self, thread_id: int, *, exclude: Sequence[int], limit: int
    ) -> tuple[RelatedThread, ...]:
        return tuple(
            thread
            for tid in nearest_thread_ids(self.conn, thread_id, exclude=exclude, limit=limit)
            if (thread := self.read.thread_candidate(tid)) is not None
        )

    def _candidate(self, mid: int, hit: dict[str, Any]) -> Candidate | None:
        mail = self.read.mail_text(mid)
        if mail is None:
            return None
        carrier = hit.get("carrier_mail_id")
        if isinstance(carrier, int):
            mail = replace(mail, row=replace(mail.row, carrier_mail_id=carrier))
        matched = self._passage(mail, hit.get("location") or {})
        if matched is None:
            return None
        other_chunks = tuple(
            part for loc in hit.get("other_chunks", ()) if (part := self._passage(mail, loc)) is not None
        )
        return Candidate(
            matched.row,
            matched.owner_kind,
            matched.part,
            matched.attachment_id,
            matched.blob_hash,
            matched.text,
            matched.file_name,
            matched.location,
            other_chunks=other_chunks,
        )

    def _passage(self, mail: MailText, location: dict[str, Any]) -> Passage | None:
        mid = mail.row.mail_id
        if location.get("stale"):
            return None
        kind = location.get("owner_kind", "mail")
        part = location.get("part", "mail_body")
        digest, aid, name = None, None, None
        if kind == "mail" and part == "quote":
            text = quote_text(quote_blocks(self.conn, mid).get(mid, ()))
        elif kind == "mail":
            text = clean_text(mail.body if mail.new_body is None else mail.new_body)
        else:
            digest = str(location.get("owner_key", ""))
            ref = next((f for f in mail.files if f.blob_hash == digest), None)
            if ref is None:
                return None
            aid, name = ref.attachment_id, ref.name
            value = self.read.file_text(mid, digest)
            if not value:
                return None
            text = clean_text(value)
        start, end, chunk_id = location.get("start"), location.get("end"), location.get("id")
        span = None
        if isinstance(start, int) and isinstance(end, int):
            text = text[start:end]
            if isinstance(chunk_id, int):
                span = ChunkLocation(chunk_id, start, end)
        if not text:
            return None
        return Passage(mail.row, kind, part, aid, digest, text, name, span, location.get("distance_rank"))
