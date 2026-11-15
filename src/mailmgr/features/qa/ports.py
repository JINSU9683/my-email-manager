"""질문 기능이 쓰는 읽기 전용 경계. 기능 간 조립은 app이 맡는다."""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Protocol

from langchain_core.messages import BaseMessage

from mailmgr.core.llm.gateway import LlmResult
from mailmgr.core.llm.tools import ToolSpec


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
class AttachmentMatches:
    """첨부 이름으로 찾은 메일과 그 메일에서 맞은 첨부 이름.

    match는 찾은 단계다: substring(부분 일치), keyword(이름 색인 키워드), similar(이름 벡터의 비슷한 이름).
    """

    mails: tuple[tuple[MailRow, tuple[str, ...]], ...] = ()
    match: str = "substring"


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
    def mails_with_attachment(
        self, name: str, *, newest_first: bool = False, limit: int = 20
    ) -> AttachmentMatches: ...
    def unreplied_candidates(self, *, days: int = 30, limit: int = 60) -> list[UnrepliedCandidate]: ...
    def mail_text(self, mail_id: int) -> MailText | None: ...
    def file_text(self, mail_id: int, blob_hash: str) -> str | None: ...
    def content_images(self, mail_id: int) -> list[FileRef]:
        """대상 메일의 내용 이미지(본문 이미지 먼저, 이미지 첨부 다음, 장식 제외). 대상이 아니면 빈 목록."""
        ...

    def image_png(self, mail_id: int, blob_hash: str) -> bytes | None:
        """그 대상 메일의 내용 이미지일 때만 PNG로 바꾼 바이트. 아니거나 읽지 못하면 None."""
        ...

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


@dataclass(frozen=True)
class TokenUsage:
    """모델 호출 토큰 누적. cached_input은 input 중 공급자가 캐시에서 읽었다고 알린 부분이다."""

    input: int = 0
    cached_input: int = 0
    output: int = 0

    def __add__(self, other: "TokenUsage") -> "TokenUsage":
        return TokenUsage(
            self.input + other.input, self.cached_input + other.cached_input, self.output + other.output
        )

    def __sub__(self, other: "TokenUsage") -> "TokenUsage":
        return TokenUsage(
            self.input - other.input, self.cached_input - other.cached_input, self.output - other.output
        )

    def as_dict(self) -> dict[str, int]:
        return {"input": self.input, "cached_input": self.cached_input, "output": self.output}


class QaLlm(Protocol):
    def call(
        self,
        stage: str,
        messages: Sequence[BaseMessage],
        *,
        tools: Sequence[ToolSpec] | None = None,
        validate: Callable[[str], object] | None = None,
        time_left: float | None = None,
    ) -> LlmResult: ...

    def input_chars(self, stage: str) -> int: ...

    def usage(self) -> TokenUsage:
        """이 객체로 부른 모든 시도(실패·재시도 포함)의 토큰 누적."""
        ...


@dataclass(frozen=True)
class Deps:
    read: QaReadPort
    search: QaSearchPort
    llm: QaLlm


@dataclass(frozen=True)
class EvidenceResult:
    """장부 번호만 반환한다. 원문 전체를 메인 에이전트에 넘기지 않는다."""

    evidence: tuple[int, ...] = ()
    images: tuple[int, ...] = ()
    notices: tuple[str, ...] = ()
    note: str = ""


@dataclass(frozen=True)
class InquiryResult:
    rows: tuple[MailRow, ...] = ()
    evidence: tuple[int, ...] = ()
    notices: tuple[str, ...] = ()
