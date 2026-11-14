"""질문 기능이 쓰는 읽기 전용 경계. 기능 간 조립은 app이 맡는다."""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class Identity:
    addresses: tuple[str, ...]
    names: tuple[str, ...]


@dataclass(frozen=True)
class MailQuery:
    date_from: str | None = None
    date_to: str | None = None
    sender: str | None = None
    participant: str | None = None
    folders: tuple[str, ...] = ()
    has_attachment: bool | None = None
    state: str | None = None
    to_me: str | None = None


@dataclass(frozen=True)
class MailRow:
    mail_id: int
    thread_id: int | None
    subject: str
    sender_name: str | None
    sender_address: str | None
    date: str | None
    state: str
    has_attachment: bool
    summary: str | None


@dataclass(frozen=True)
class FileRef:
    blob_hash: str
    attachment_id: int | None
    name: str | None
    kind: str
    has_text: bool
    description: str | None


@dataclass(frozen=True)
class MailText:
    row: MailRow
    recipients: tuple[tuple[str, str | None, str | None], ...]
    body: str
    files: tuple[FileRef, ...]


@dataclass(frozen=True)
class UnrepliedCandidate:
    row: MailRow
    body: str


@dataclass(frozen=True)
class Candidate:
    row: MailRow
    owner_kind: str
    part: str
    attachment_id: int | None
    blob_hash: str | None
    text: str


@dataclass(frozen=True)
class SearchOutcome:
    candidates: tuple[Candidate, ...]
    keyword_only: bool


class QaReadPort(Protocol):
    def identity(self) -> Identity: ...
    def count_mails(self, query: MailQuery) -> int: ...
    def list_mails(
        self, query: MailQuery, *, newest_first: bool = True, limit: int = 20
    ) -> list[MailRow]: ...
    def thread_of(self, mail_id: int) -> list[MailRow]: ...
    def unreplied_candidates(self, *, days: int = 30, limit: int = 60) -> list[UnrepliedCandidate]: ...
    def mail_text(self, mail_id: int) -> MailText | None: ...
    def file_text(self, mail_id: int, blob_hash: str) -> str | None: ...
    def okf_read(self, path: str) -> str | None: ...
    def rows(self, mail_ids: Sequence[int]) -> list[MailRow]: ...
    def mailbox_filter(self, query: MailQuery) -> dict[str, object] | None: ...


class QaSearchPort(Protocol):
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
    ) -> SearchOutcome: ...
