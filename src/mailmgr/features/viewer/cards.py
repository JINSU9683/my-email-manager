"""스레드 카드 탭의 읽기 계약."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

from mailmgr.features.viewer.mailbox import MailboxCursor


@dataclass(frozen=True)
class CardCursor:
    time: str
    id: int
    priority: int

    def encode(self) -> str:
        cursor = MailboxCursor(self.time, self.id).encode()
        return f"{self.priority}.{cursor}" if self.priority else cursor

    @classmethod
    def decode(cls, value: str) -> CardCursor:
        rank, separator, position = value.partition(".")
        if separator and rank not in ("1", "2", "3"):
            raise ValueError("스레드 카드 정렬 순서가 올바르지 않습니다")
        cursor = MailboxCursor.decode(position if separator else value)
        return cls(cursor.time, cursor.id, int(rank) if separator else 0)


class CardState(StrEnum):
    OPEN = "open"
    RESOLVED = "resolved"
    UNKNOWN = "unknown"


class CardSort(StrEnum):
    RECENT = "recent"
    OPEN = "open"
    TIMELINE = "timeline"


@dataclass(frozen=True)
class CardFilter:
    q: str = ""
    states: tuple[CardState, ...] = ()
    failed: bool = False
    sort: CardSort = CardSort.RECENT


@dataclass(frozen=True)
class CardCounts:
    decision: int = 0
    change: int = 0
    result: int = 0
    action: int = 0


@dataclass(frozen=True)
class CardLine:
    thread_id: int
    subject: str
    last_at: str
    mail_count: int
    status: str
    state: CardState
    summary: str
    counts: CardCounts
    favorite: bool = False


@dataclass(frozen=True)
class CardMail:
    mail_id: int
    sent_at: str | None
    sender: str
    role: str | None
    line: str
    after_card: bool


@dataclass(frozen=True)
class CardItem:
    kind: str
    text: str
    owner: str
    due: str
    item_state: str
    mail_id: int
    quote: str


@dataclass(frozen=True)
class CardIssueItem:
    no: str
    kind: str
    text: str
    mail_id: int
    owner: str
    due: str
    direction: str
    state: str
    replaces: str | None
    superseded_by: str | None


@dataclass(frozen=True)
class CardHistory:
    seq: int
    status: str
    reason: str
    mail_id: int
    at: str


@dataclass(frozen=True)
class CardIssue:
    no: str
    title: str
    status: str
    judgment: str
    mail_id: int
    history: tuple[CardHistory, ...]
    items: tuple[CardIssueItem, ...]
    links: tuple[str, ...]


@dataclass(frozen=True)
class EvidenceContext:
    mail_id: int
    before: str
    quote: str
    after: str


@dataclass(frozen=True)
class CardDetail:
    line: CardLine
    detail: str
    participants: tuple[dict[str, str | None], ...]
    first_at: str
    method: str
    model: str | None
    created_at: str
    truncated: bool
    new_mails: int
    state_mail_id: int | None
    state_quote: str
    mails: tuple[CardMail, ...]
    items: tuple[CardItem, ...]
    format: int = 1
    issues: tuple[CardIssue, ...] = ()
    reflected: int = 0
    total: int = 0


@dataclass(frozen=True)
class CardPage:
    items: tuple[CardLine, ...]
    next_cursor: str | None
    has_cards: bool


class CardQueryPort(Protocol):
    def page(self, filters: CardFilter, cursor: CardCursor | None, limit: int = 50) -> CardPage: ...

    def detail(self, thread_id: int) -> CardDetail | None: ...

    def evidence(self, thread_id: int, ref: str) -> EvidenceContext | None: ...
