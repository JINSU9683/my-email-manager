"""메일함의 읽기 계약. 저장 방식과 다른 기능 모듈을 알지 못한다."""

from __future__ import annotations

import base64
import binascii
import json
from dataclasses import dataclass
from typing import Any, Literal, Protocol


@dataclass(frozen=True)
class MailboxFilter:
    view: Literal["thread", "mail"] = "thread"
    folders: tuple[int, ...] = ()
    start: str | None = None
    end: str | None = None
    sender: str = ""
    participant: str = ""
    recipient: Literal["to_me", "cc_me"] | None = None
    state: Literal["indexed", "record_only"] | None = None
    has_attachment: bool = False
    q: str = ""


@dataclass(frozen=True)
class MailboxCursor:
    time: str
    id: int

    def encode(self) -> str:
        return base64.urlsafe_b64encode(json.dumps([1, self.time, self.id]).encode()).decode().rstrip("=")

    @classmethod
    def decode(cls, value: str) -> MailboxCursor:
        try:
            version, time, identifier = json.loads(
                base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)
            )
            if version != 1 or not isinstance(time, str) or len(time) > 40 or type(identifier) is not int:
                raise ValueError
            return cls(time, identifier)
        except (ValueError, TypeError, binascii.Error, UnicodeError):
            raise ValueError("메일함 커서가 올바르지 않습니다") from None


@dataclass(frozen=True)
class MailboxLine:
    id: int
    mail_id: int
    thread_id: int | None
    subject: str
    time: str
    participants: tuple[dict[str, str | None], ...]
    participant_count: int
    mail_count: int
    summary: str
    summary_fallback: bool
    has_attachments: bool
    restored: bool
    record_only: bool
    not_indexed: bool
    interpretation_pending: bool


@dataclass(frozen=True)
class MailboxPage:
    items: tuple[MailboxLine, ...]
    next_cursor: str | None
    has_mail: bool
    show_interpretation_pending: bool


class MailboxQueryPort(Protocol):
    def page(self, filters: MailboxFilter, cursor: MailboxCursor | None, limit: int = 50) -> MailboxPage: ...

    def thread(self, thread_id: int) -> tuple[MailboxLine, ...]: ...

    def facets(self, prefix: str) -> dict[str, Any]: ...
