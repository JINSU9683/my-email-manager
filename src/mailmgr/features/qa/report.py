"""읽은 원천의 표시와 원문 인용 등록."""

from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from mailmgr.core.markdown.excerpt import compact_excerpt, matched_excerpt
from mailmgr.features.qa.domain.ledger import Ledger
from mailmgr.features.qa.ports import MailRow, MailText, Passage, QaReadPort

SOURCE_LABELS = {
    "mail_header": "머리글",
    "mail_body": "본문",
    "quote": "인용부",
    "attachment_text": "첨부 글",
    "image_text": "이미지 글",
    "scan_text": "첨부 글",
}


def source_prefix(number: int, part: str, location: str) -> str:
    return f"[원천 {number}] ({SOURCE_LABELS[part]}) {location}"


def row_header(row: MailRow) -> dict[str, object]:
    """모델 요약을 섞지 않은 짧은 메일 머리글."""
    return dict(
        mail_id=row.mail_id,
        subject=row.subject[:300],
        sender_name=(row.sender_name or "")[:150],
        sender_address=(row.sender_address or "")[:254],
        date=row.date,
    )


def header_line(text: str | None, limit: int = 300) -> str:
    return " ".join((text or "").split())[:limit]


def _person(name: str | None, address: str | None) -> str:
    return f"{name} <{address}>" if name and address else name or address or ""


def _recipients(recipients: Sequence[tuple[str, str | None, str | None]]) -> str:
    return ", ".join(_person(name, addr) for _, name, addr in recipients)


def mail_header_fields(row: MailRow, recipients: Sequence[tuple[str, str | None, str | None]]) -> list[str]:
    sender = _person(row.sender_name, row.sender_address)
    recipients_text = _recipients(recipients)
    return [
        f"제목: {header_line(row.subject)}",
        f"보낸 사람: {header_line(sender)}",
        f"받는 사람: {header_line(recipients_text)}",
        f"날짜: {header_line(row.date)}",
    ]


def mail_source_heading(row: MailRow, mail: MailText | None) -> tuple[tuple[str, str, str], tuple[str, ...]]:
    heading = (
        f"메일 {row.mail_id}·{header_line(row.date, 10)}",
        header_line(_person(row.sender_name, row.sender_address), 80),
        header_line(row.subject, 80),
    )
    if mail is None:
        return heading, ()
    recipients = header_line(_recipients(mail.recipients), 150)
    names = header_line(", ".join(ref.name for ref in mail.files if ref.name), 150)
    details = tuple(
        f"{label}: {text}" for label, text in (("받는 사람", recipients), ("첨부", names)) if text
    )
    return heading, details


@dataclass(frozen=True)
class QuoteRegistration:
    source: Any
    quote: Any
    registered: int | None = None
    reason: str | None = None
    detail: str | None = None
    duplicate: bool = False

    def reader_event(self) -> dict[str, Any]:
        event = dict(source=self.source, quote=self.quote, registered=self.registered, reason=self.detail)
        if self.duplicate:
            event["duplicate"] = True
        return event


class ReportQuotes:
    """재보고와 탐색 중 인용에서 처음 등록한 인용을 재사용한다."""

    def __init__(
        self,
        sources: Mapping[int, Passage],
        read: QaReadPort,
        ledger: Ledger,
        check_cancel: Callable[[], None],
        *,
        deduplicate: bool = False,
    ) -> None:
        self.sources = sources
        self.read = read
        self.ledger = ledger
        self.check_cancel = check_cancel
        self.deduplicate = deduplicate
        self.accepted: dict[int, dict[str, int]] = {}
        self.counts: Counter[int] = Counter()

    def _alternate(self, source: int, mail_id: int, quote: str) -> int | None:
        for number in reversed(tuple(self.sources)):
            self.check_cancel()
            candidate = self.sources[number]
            if number == source or candidate.row.mail_id != mail_id:
                continue
            if matched_excerpt(candidate.text, quote) is not None:
                return number
        return None

    def register(
        self,
        items: Sequence[object],
        headers: Mapping[int, Mapping[str, object]],
        *,
        retry: bool,
        source_limit: int | None = None,
    ) -> Iterator[QuoteRegistration]:
        # 근거 찾기는 첫 보고의 시도 수를, 탐색은 여러 호출에서 새로 등록한 수를 제한한다.
        attempted: Counter[int] = Counter()
        for item in items:
            self.check_cancel()
            source = item.get("source") if isinstance(item, dict) else None
            quote = item.get("quote") if isinstance(item, dict) else None
            over_limit = False
            if source_limit is not None and type(source) is int and not (retry or self.deduplicate):
                attempted[source] += 1
                over_limit = attempted[source] > source_limit
            yield self._register(
                QuoteRegistration(source, quote),
                headers,
                retry=retry,
                source_limit=source_limit,
                over_limit=over_limit,
            )

    def _register(
        self,
        entry: QuoteRegistration,
        headers: Mapping[int, Mapping[str, object]],
        *,
        retry: bool,
        source_limit: int | None = None,
        over_limit: bool = False,
    ) -> QuoteRegistration:
        source, quote = entry.source, entry.quote
        if type(source) is not int or not isinstance(quote, str):
            return replace(entry, reason="invalid_quote", detail="원천 번호와 인용할 글을 넣으세요.")
        original = self.sources.get(source)
        if original is None:
            return replace(entry, reason="unknown_source", detail=f"원천 {source}를 읽은 적이 없습니다.")
        limit_detail = f"원천 {source}에서는 인용을 최대 {source_limit}개까지만 받습니다."
        if over_limit:
            return replace(entry, reason="quote_limit", detail=limit_detail)
        if source not in headers:
            return replace(entry, reason="empty_source", detail=f"원천 {source}에 인용할 글이 없습니다.")
        if not self.read.rows([original.row.mail_id]):
            return replace(
                entry, reason="mail_unavailable", detail=f"원천 {source}의 메일을 읽을 수 없습니다."
            )
        if (retry or self.deduplicate) and (previous := self.accepted.get(source)):
            matched = matched_excerpt(original.text, quote)
            if matched is not None and (known := previous.get(compact_excerpt(matched))) is not None:
                return replace(entry, registered=known, duplicate=True)
        if source_limit is not None and self.counts[source] >= source_limit:
            return replace(entry, reason="quote_limit", detail=limit_detail)
        number = self.ledger.add_passage(
            original.row.mail_id,
            original.text,
            quote,
            header=headers[source],
            owner_kind=original.owner_kind,
            part=original.part,
            attachment_id=original.attachment_id,
            blob_hash=original.blob_hash,
        )
        if number is None:
            detail = f"원천 {source}에 그 글이 없습니다."
            if not retry and (alternate := self._alternate(source, original.row.mail_id, quote)):
                label = SOURCE_LABELS[self.sources[alternate].part]
                detail += f" 같은 메일에서 그 글이 있는 {label}은 원천 {alternate}입니다."
            return replace(entry, reason="quote_mismatch", detail=detail)
        self.accepted.setdefault(source, {}).setdefault(compact_excerpt(self.ledger.get(number).text), number)
        self.counts[source] += 1
        return replace(entry, registered=number)


def report_feedback(
    entries: Sequence[QuoteRegistration],
    instruction: str,
    *,
    source_lines: Mapping[int, str] | None = None,
    excess: int = 0,
    include_success: bool = False,
) -> dict[str, Any] | None:
    registered = []
    rejected = []
    for index, entry in enumerate(entries, 1):
        if entry.registered is not None:
            item = dict(index=index, source=entry.source)
            if source_lines is not None:
                item["line_range"] = source_lines[entry.source]
            item["n"] = entry.registered
            registered.append(item)
        elif entry.detail is not None:
            rejected.append(dict(index=index, reason=entry.detail))
    if excess:
        reason = f"한 번에 인용 {len(entries)}개까지만 받습니다."
        rejected.append(dict(index=len(entries) + 1, count=excess, reason=reason))
    if rejected:
        return dict(registered=registered, rejected=rejected, note=f"등록된 항목은 유지됩니다. {instruction}")
    return dict(registered=registered, rejected=rejected) if include_success else None
