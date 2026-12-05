"""질문 기능이 쓰는 읽기 전용 경계. 기능 간 조립은 app이 맡는다."""

from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol

from langchain_core.messages import BaseMessage

from mailmgr.core.llm.gateway import LlmResult
from mailmgr.core.llm.tools import ToolSpec
from mailmgr.features.qa.domain.okf import OkfName
from mailmgr.features.qa.domain.people import ContactRecord as ContactRecord
from mailmgr.features.qa.settings import ToolChoice
from mailmgr.features.qa.skills import Skill


@dataclass(frozen=True)
class Identity:
    addresses: tuple[str, ...]
    names: tuple[str, ...]
    # 주소록의 내 서명 칸과 프로필의 주요 업무(2026-11-29). 모르면 빈 글.
    org: str = ""
    dept: str = ""
    title: str = ""
    work: str = ""


@dataclass(frozen=True)
class MailQuery:
    date_from: str | None = None
    date_to: str | None = None
    # 사람 조건: 이름·주소 일부, 앞의 "!"는 그런 사람이 없음(domain/person_filter.py).
    sender: str | None = None  # 보낸 사람. "me"는 내가 보낸 메일
    recipient: str | None = None  # 받는 사람(To)·참조. "me"는 받은 메일 전부(내가 보내지 않은 메일)
    cc: str | None = None  # 참조
    to: str | None = None  # 받는 사람(To) 칸만. "me"는 내 주소
    folders: tuple[str, ...] = ()
    has_attachment: bool | None = None
    state: str | None = None
    domains: tuple[str, ...] = ()  # sender=me면 받는 사람·참조 도메인, recipient=me면 보낸 사람 도메인
    subject: tuple[str, ...] = ()  # 제목에 그중 하나라도 든 메일(대소문자 무시)
    mail_ids: tuple[int, ...] = ()  # 이 메일들 안에서만
    thread_ids: tuple[int, ...] = ()  # 이 스레드들의 메일(mail_ids와 함께 주면 둘 중 하나에 든 메일)


@dataclass(frozen=True)
class MailDetails:
    """목록 줄에 붙이는 받는 사람·참조((이름, 주소))와 첨부 이름(본문 이미지 제외)."""

    to: tuple[tuple[str | None, str], ...] = ()
    cc: tuple[tuple[str | None, str], ...] = ()
    attachments: tuple[str, ...] = ()


@dataclass(frozen=True)
class MailGroup:
    """묶어 세기의 한 묶음. name은 보낸 사람별일 때 그 주소로 가장 많이 쓴 이름이다."""

    key: str
    count: int
    name: str | None = None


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
    carrier_mail_id: int | None = None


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
    new_body: str | None = None  # 인용을 붙였을 때의 새 본문. None이면 body가 새 본문이다.


@dataclass(frozen=True)
class UnrepliedCandidate:
    row: MailRow
    body: str


@dataclass(frozen=True)
class FileVersion:
    blob_hash: str
    name: str
    ordinal: int
    total: int
    is_latest: bool
    first: MailRow


@dataclass(frozen=True)
class AttachmentFile:
    blob_hash: str
    name: str
    first: MailRow
    mails: tuple[MailRow, ...]
    version: FileVersion | None = None
    others: tuple[FileVersion, ...] = ()


@dataclass(frozen=True)
class AttachmentMatches:
    """첨부 이름으로 찾은 메일과 그 메일에서 맞은 첨부 이름.

    match는 찾은 단계다: substring(부분 일치), keyword(이름 색인 키워드), similar(이름 벡터의 비슷한 이름).
    """

    mails: tuple[tuple[MailRow, tuple[str, ...]], ...] = ()
    match: str = "substring"
    files: tuple[AttachmentFile, ...] = ()


@dataclass(frozen=True)
class ChunkLocation:
    chunk_id: int
    start: int
    end: int


@dataclass(frozen=True)
class Passage:
    row: MailRow
    owner_kind: str
    part: str
    attachment_id: int | None
    blob_hash: str | None
    text: str
    file_name: str | None = None
    location: ChunkLocation | None = None
    distance_rank: int | None = None


@dataclass(frozen=True)
class Candidate(Passage):
    other_chunks: tuple[Passage, ...] = ()


@dataclass(frozen=True)
class ThreadMember:
    row: MailRow
    parent_mail_id: int | None  # 회신한 메일. 대상 메일이 아니면 None이다.


@dataclass(frozen=True)
class RelatedThread:
    """관련 스레드. 메일 수·기간·마지막 메일은 대상 메일만으로 센다.

    basis는 이어진 이유다: conversation(같은 대화 키·갈라진 스레드), attachment(같은 첨부),
    subject(제목 낱말), similar(카드 벡터).
    """

    thread_id: int
    subject: str
    first_date: str | None
    count: int
    last: MailRow
    basis: str
    card_summary: str | None = None


@dataclass(frozen=True)
class SearchOutcome:
    candidates: tuple[Candidate, ...]
    keyword_only: bool


@dataclass(frozen=True)
class CardItem:
    kind: str
    text: str
    mail_id: int
    quote: str
    owner: str
    due: str


@dataclass(frozen=True)
class ThreadCard:
    summary: str
    lines: tuple[tuple[int, str, str], ...]
    items: tuple[CardItem, ...]
    stale: int


@dataclass(frozen=True)
class ThreadStatus:
    members: tuple[ThreadMember, ...]  # 보낸 순서
    participants: tuple[str, ...]
    related: tuple[RelatedThread, ...] = ()
    card: ThreadCard | None = None


@dataclass(frozen=True)
class GrepHit:
    row: MailRow
    owner_kind: str  # mail | attachment | image
    part: str  # mail_body | attachment_text | image_text | file_name
    attachment_id: int | None
    blob_hash: str | None
    source: str  # 근거 등록의 원천 글(그 본문·파일 글 전체)
    line: str  # 맞은 원문 줄
    file_name: str | None = None  # 첨부·이미지에서 맞았으면 그 파일 이름


@dataclass(frozen=True)
class GrepTarget:
    """메인 grep이 찾는 글 하나(본문, 첨부 이름, 첨부·이미지 글)."""

    row: MailRow
    owner_kind: str  # mail | attachment | image
    part: str  # mail_body | attachment_text | image_text | file_name
    attachment_id: int | None
    blob_hash: str | None
    text: str
    file_name: str | None = None
    okf_path: str | None = None


@dataclass(frozen=True)
class SqlResult:
    columns: tuple[str, ...] = ()
    rows: tuple[tuple[object, ...], ...] = ()  # 보일 행(limit까지)
    total: int = 0  # 전체 행 수
    error: str | None = None


@dataclass(frozen=True)
class GrepResult:
    hits: tuple[GrepHit, ...] = ()  # 최신 메일 먼저
    total: int = 0  # 맞은 줄 수. hits보다 많을 수 있다.


class QaReadPort(Protocol):
    def mail_ids_matching(self, query: MailQuery) -> frozenset[int]: ...

    def identity(self) -> Identity: ...
    def count_mails(self, query: MailQuery) -> int: ...
    def list_mails(
        self, query: MailQuery, *, newest_first: bool = True, limit: int = 20, offset: int = 0
    ) -> list[MailRow]: ...
    def mail_details(self, mail_ids: Sequence[int]) -> dict[int, MailDetails]:
        """대상 메일의 받는 사람·참조·첨부 이름. 대상이 아닌 메일은 빠진다."""
        ...

    def group_mails(self, query: MailQuery, by: str) -> list[MailGroup]:
        """by(sender·sender_domain·date)로 묶은 수. 많은 순(date는 날짜 순)."""
        ...

    def contacts(
        self, query: str, limit: int, *, exclude: Sequence[str] = ()
    ) -> tuple[list[ContactRecord], int]:
        """주소록에서 질의에 맞는 사람(정확히 맞은 이름·주소 먼저, 키워드·벡터 순위)과 맞은 전체 수.

        대상 메일에 나온 주소만, exclude 주소는 뺀다.
        """
        ...

    def contact(self, address: str) -> ContactRecord | None:
        """주소 하나의 주소록 줄. 대상 메일에 나오지 않으면 None."""
        ...

    def mention_domains(
        self, tokens: Sequence[str], *, exclude: Sequence[str] = (), limit: int = 5
    ) -> list[tuple[str, int]]:
        """제목·본문에 낱말이 모두 든 메일의 보낸 사람·받는 사람 도메인별 메일 수(exclude 도메인은 뺌)."""
        ...

    def thread_of(self, mail_id: int) -> list[MailRow]: ...
    def thread_card(self, thread_id: int) -> ThreadCard | None: ...
    def thread_status(self, mail_id: int) -> ThreadStatus | None:
        """그 메일 스레드의 대상 메일(보낸 순서)과 관련 스레드. 대상 메일이 아니면 None."""
        ...

    def grep_mail(self, text: str, mail_ids: Sequence[int] | None = None, *, limit: int = 100) -> GrepResult:
        """대상 메일의 새 본문·첨부 글·첨부 이름에서 글자 그대로 찾은 줄. mail_ids가 없으면 모든 대상 메일."""
        ...

    def grep_targets(
        self,
        query: MailQuery,
        mail_ids: Sequence[int] | None = None,
        scope: str = "all",
        *,
        okf_path_matches: Callable[[str], bool] | None = None,
        thread_id: int | None = None,
    ) -> Iterator[GrepTarget]:
        """글자 찾기 대상. 최신 메일 먼저, 메일마다 본문 → 첨부 이름·첨부 글 순서.

        메인은 mail_ids가 있으면 query를 쓰지 않는다. 직접 탐색은 OKF 주소와 모든 좁히기 조건을 적용한다.
        scope는 body·attachments·all. thread_id가 있으면 나머지 조건과 함께 적용한다.
        """
        ...

    def sql_search(self, sql: str, *, limit: int = 50) -> SqlResult:
        """질문용 뷰(mails·recipients·attachments)에만 읽기 전용 SELECT 하나를 실행한다."""
        ...

    def mails_with_attachment(
        self, name: str, *, newest_first: bool = False, limit: int = 20
    ) -> AttachmentMatches: ...
    def file_versions(self, blob_hash: str) -> tuple[FileVersion, ...]:
        """계보의 판 순서. 처음 실린 메일이 지금 대상이 아닌 판은 뺀다."""
        ...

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
    def okf_names(self, *, include_virtual: bool = False) -> Sequence[OkfName]: ...
    def okf_source(self, path: str) -> tuple[int, str | None] | None:
        """메일 또는 첨부 글 문서가 가리키는 메일 번호와 첨부 해시."""
        ...

    def okf_mail_path(self, mail_id: int, blob_hash: str | None = None) -> str | None:
        """대상 메일의 경로. 첨부 글 문서가 있으면 그 경로를 우선한다."""
        ...

    def rows(self, mail_ids: Sequence[int]) -> list[MailRow]: ...
    def mailbox_filter(self, query: MailQuery) -> dict[str, object] | None: ...


class QaSearchPort(Protocol):
    def search(
        self,
        query: str,
        *,
        date_from: str | None = None,
        date_to: str | None = None,
        mail_ids: frozenset[int] | None = None,
        in_attachments: bool = False,
        limit: int = 8,
        evidence_chunks: int = 1,
        ready_wait: float = 15.0,
        check_cancel: Callable[[], None] | None = None,
    ) -> SearchOutcome: ...

    def similar_threads(
        self, thread_id: int, *, exclude: Sequence[int], limit: int
    ) -> tuple[RelatedThread, ...]: ...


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


@dataclass(frozen=True)
class AttemptUsage:
    tokens: TokenUsage
    context_limit: int


usage_sink: ContextVar[list[AttemptUsage] | None] = ContextVar("qa_usage_sink", default=None)


@dataclass(frozen=True)
class MainContext:
    tokens: int
    limit: int
    sent_chars: int

    def as_dict(self) -> dict[str, int]:
        return {"tokens": self.tokens, "limit": self.limit, "sent_chars": self.sent_chars}


DEFAULT_RATIO = 0.5
graph_main_request: ContextVar[bool] = ContextVar("graph_main_request", default=False)


@dataclass(frozen=True)
class ContextConfig:
    model: str
    limit: int
    max_tokens: int


class QaLlm(Protocol):
    def call(
        self,
        stage: str,
        messages: Sequence[BaseMessage],
        *,
        tools: Sequence[ToolSpec] | None = None,
        validate: Callable[[str], object] | None = None,
        time_left: float | None = None,
        on_delta: Callable[[str], None] | None = None,
        on_thinking: Callable[[str], None] | None = None,
        max_tokens: int | None = None,
    ) -> LlmResult:
        """max_tokens는 이 호출에만 쓸 출력 상한이다. qa_main에 주면 대화 요약 호출로 다룬다
        (단계 설정은 바꾸지 않고, 도구 정의는 보내되 응답은 글로 받는다)."""
        ...

    def input_chars(self, stage: str, *, body_only: bool = False, ratio: float | None = None) -> int: ...

    def context_config(self) -> ContextConfig: ...

    def main_request_overhead(self, tools: Sequence[ToolSpec], *, has_addendum: bool) -> tuple[int, int]:
        """메인 호출에 덧붙는 시스템·도구 글자 수와 메인 단계의 최대 출력 토큰."""
        ...

    def usage(self) -> TokenUsage:
        """이 객체로 부른 모든 시도(실패·재시도 포함)의 토큰 누적."""
        ...


@dataclass(frozen=True)
class Deps:
    read: QaReadPort
    search: QaSearchPort
    llm: QaLlm
    now: Callable[[], datetime] = lambda: datetime.now().astimezone()
    """메인 안내의 "오늘". 답변 평가만 기준 시각으로 바꾼다."""
    subagent_scope: Callable[[], AbstractContextManager["Deps"]] | None = None
    """동시 실행 스레드에서 열고 닫는 작업 전용 포트."""
    skills: tuple[Skill, ...] = ()
    """메인이 read_skill로 읽는 스킬(2026-11-29). 없으면 도구와 목록을 붙이지 않는다. 꺼진 것은 뺐다."""
    tools: ToolChoice = field(default_factory=ToolChoice)
    """에이전트별 꺼진 도구와 꺼진 스킬(2026-12-03). 실행 과정 기록에도 쓴다."""
    activity: Callable[[dict[str, Any]], None] | None = None
    """질문 화면의 실행 내역. 서브에이전트에는 상위 호출을 연결해 전달한다."""
    observe_activity_mails: Callable[[Iterable[int]], None] | None = None
    """하위 에이전트가 본 메일을 병렬 장부의 결과와 별개로 턴에 연결한다."""


@dataclass(frozen=True)
class EvidenceResult:
    """장부 번호만 반환한다. 원문 전체를 메인 에이전트에 넘기지 않는다."""

    evidence: tuple[int, ...] = ()
    images: tuple[int, ...] = ()
    notices: tuple[str, ...] = ()
    note: str = ""
    # 읽기·탐색 서브 에이전트 진단 기록(호출 수·끝난 이유·도구 호출·보고 근거). 메일 글은 넣지 않는다.
    trace: Mapping[str, Any] | None = None
    # 벤치마크에서만 요청하는 원문 포함 동작 이력.
    history: list[dict[str, Any]] | None = None


@dataclass(frozen=True)
class InquiryResult:
    rows: tuple[MailRow, ...] = ()
    evidence: tuple[int, ...] = ()
    notices: tuple[str, ...] = ()
