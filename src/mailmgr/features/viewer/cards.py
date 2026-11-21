"""스레드 카드 탭의 읽기 계약."""

from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

from mailmgr.features.viewer.mailbox import MailboxCursor

CardCursor = MailboxCursor


class CardState(StrEnum):
    OPEN = "open"
    RESOLVED = "resolved"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class CardFilter:
    q: str = ""
    states: tuple[CardState, ...] = ()
    failed: bool = False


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


@dataclass(frozen=True)
class CardPage:
    items: tuple[CardLine, ...]
    next_cursor: str | None
    has_cards: bool


class CardQueryPort(Protocol):
    def page(self, filters: CardFilter, cursor: CardCursor | None, limit: int = 50) -> CardPage: ...

    def detail(self, thread_id: int) -> CardDetail | None: ...
