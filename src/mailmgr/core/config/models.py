"""설정 파일의 형식. 기능별 도메인 정책은 각 기능의 어댑터가 검사한다."""

from collections.abc import Mapping
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator, model_validator

from mailmgr.core.file_skip import normalize_extensions


class ConfigModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Viewer(ConfigModel):
    block_external_images: bool = False


class Mailbox(ConfigModel):
    show_interpretation_pending: bool = False


class Window(ConfigModel):
    start: str = Field(default="02:00", pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")
    end: str = Field(default="07:00", pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")

    @model_validator(mode="after")
    def distinct(self) -> "Window":
        if self.start == self.end:
            raise ValueError("시작과 종료 시각은 달라야 합니다")
        return self


class WeeklyWindow(ConfigModel):
    weekday: Window
    weekend: Window


# 외부 API 해석의 최대 동시 처리 칸 수(첨부 설계 "동시 처리 수", 2026-12-09 16 → 32)
MAX_LANES = 32


class Interpretation(ConfigModel):
    window: Window | WeeklyWindow = Field(default_factory=Window)
    # 해석 단계가 모두 사내·외부 API일 때 동시에 해석할 항목 수(첨부 설계 "외부 API 동시 해석").
    parallel: int = Field(default=16, ge=1, le=MAX_LANES, strict=True)


class Attachments(ConfigModel):
    # 옛 attachments.office는 불리언·객체 양쪽을 손실 없이 내보낸다.
    office: JsonValue = None
    office_enabled: bool | None = None
    skip_extensions: list[str] = Field(default_factory=list)

    @field_validator("skip_extensions")
    @classmethod
    def normalized_skip_extensions(cls, value: list[str]) -> list[str]:
        return normalize_extensions(value)


class EndpointDocument(ConfigModel):
    # 연결 저장 API(`^[\w-]{1,64}$`)와 같은 규칙. 예전에 저장한 한글 이름도 그대로 옮겨야 한다.
    name: str = Field(min_length=1, max_length=64, pattern=r"^[\w-]+$")
    kind: Literal["openai", "anthropic", "codex_exec", "claude_cli", "gemini"]
    base_url: str = Field(min_length=1)
    credential_name: str | None = None
    rpm: int | None = Field(default=None, ge=1, le=10000)
    # 평가 실행(qa eval·벤치마크) 요청에 X-Request-Tag를 붙인다. 기본 꺼짐, 측정 설정의 프록시 연결에만 켠다.
    request_tag: bool = False

    @model_validator(mode="before")
    @classmethod
    def ignore_legacy_allowed(cls, value: Any) -> Any:
        # 이전 설정 파일에 남아 있는 allowed 키는 오류 없이 무시한다(2026-12-06 사용자 결정).
        if isinstance(value, Mapping):
            return {k: v for k, v in value.items() if k != "allowed"}
        return value


class StageDocument(ConfigModel):
    endpoint: str = Field(min_length=1)
    model: str = Field(min_length=1)
    effort: Literal["low", "medium", "high", "xhigh", "max"] | None = None
    max_tokens: int = Field(default=4096, gt=0, le=262144)
    num_ctx: int = Field(default=8192, ge=512, le=2_000_000)
    timeout: float = Field(default=600, gt=0)
    retries: int = Field(default=2, ge=0)
    thinking: bool | None = None
    retry_thinking: bool = False
    response_format: Literal["json"] | None = None
    tool_mode: Literal["native", "json"] = "native"
    temperature: float | None = Field(default=None, ge=0, le=2)
    thinking_budget: int | None = Field(default=None, ge=128, le=131072)

    @model_validator(mode="after")
    def token_budget(self) -> "StageDocument":
        if self.max_tokens >= self.num_ctx:
            raise ValueError("출력 최대 토큰은 문맥 길이보다 작아야 합니다")
        return self


class ModelDocument(ConfigModel):
    id: int = Field(gt=0)
    endpoint: str = Field(min_length=1)
    model: str = Field(min_length=1)
    created_at: str = ""


class LlmDocument(ConfigModel):
    endpoints: list[EndpointDocument] = Field(default_factory=list)
    models: list[ModelDocument] = Field(default_factory=list)
    stages: dict[Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]*$")], StageDocument] = Field(
        default_factory=dict
    )


class ProfileDocument(ConfigModel):
    names: list[Annotated[str, Field(min_length=1, max_length=100)]] = Field(
        default_factory=list, max_length=10
    )
    addresses: list[Annotated[str, Field(min_length=3, max_length=254, pattern=r"^[^\s@]+@[^\s@]+$")]] = (
        Field(default_factory=list, max_length=20)
    )

    # 주요 업무 한 문장(2026-11-29 사용자 결정). 질문 에이전트의 첫 메시지에 넣는다.
    work: Annotated[str, Field(max_length=200)] = ""

    @field_validator("addresses")
    @classmethod
    def normalized_addresses(cls, value: list[str]) -> list[str]:
        return list(dict.fromkeys(address.lower() for address in value))

    @field_validator("work", mode="before")
    @classmethod
    def one_line_work(cls, value: object) -> object:
        # 앞뒤 공백과 줄바꿈을 한 칸으로 줄인 뒤 길이를 잰다.
        return " ".join(value.split()) if isinstance(value, str) else value


class AgentToolsDocument(ConfigModel):
    """에이전트 하나의 꺼진 도구·스킬 이름(2026-12-03). 새 도구는 켜진 채로 들어간다."""

    disabled_tools: list[str] = Field(default_factory=list)
    disabled_skills: list[str] = Field(default_factory=list)


class QaTraceDocument(ConfigModel):
    # 질문 상세 기록(2026-12-13 사용자 결정: 기본 켬). 환경 변수 MAILMGR_QA_TRACE가 앞선다.
    enabled: bool = True


class QaDocument(ConfigModel):
    max_calls: int = Field(default=20, ge=2, le=20)  # 2026-11-29 사용자 결정 8 → 20
    time_limit_s: int = Field(default=300, ge=20, le=600)
    evidence_mode: Literal["grader", "direct"] = "grader"
    parallel_subagents: Literal["auto", "off"] = "off"
    auto_compact: bool = True
    auto_compact_pct: int = Field(default=100, ge=1, le=100)
    max_concurrent: int = Field(default=3, ge=1, le=8)
    agents: dict[str, AgentToolsDocument] = Field(default_factory=dict)
    trace: QaTraceDocument = Field(default_factory=QaTraceDocument)


class Capture(ConfigModel):
    # 가져오기 시작일(로컬 날짜). 없으면 전부 가져온다(수집 설계 "가져오기 시작일").
    start_date: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")


class Ingestion(ConfigModel):
    signature_anchors: list[str] = Field(default_factory=list)


class People(ConfigModel):
    # 상세 인물 카드 대상 기준(나에게 직접 보낸 메일 수)과 호출당 입력 글자 상한(설계: person-card-design.md).
    detail_min_direct: int = Field(default=5, ge=1, le=100, strict=True)
    input_chars: int = Field(default=12000, ge=500, le=100000, strict=True)


class SettingsDocument(ConfigModel):
    version: Literal[1] = 1
    viewer: Viewer = Field(default_factory=Viewer)
    mailbox: Mailbox = Field(default_factory=Mailbox)
    attachments: Attachments = Field(default_factory=Attachments)
    interpretation: Interpretation = Field(default_factory=Interpretation)
    llm: LlmDocument = Field(default_factory=LlmDocument)
    profile: ProfileDocument = Field(default_factory=ProfileDocument)
    qa: QaDocument = Field(default_factory=QaDocument)
    capture: Capture = Field(default_factory=Capture)
    ingestion: Ingestion = Field(default_factory=Ingestion)
    people: People = Field(default_factory=People)
