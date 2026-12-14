"""메인 에이전트의 읽기 전용 도구. 모델 인자와 결과 크기를 여기서 제한한다."""

import ast
import json
import re
import unicodedata
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor, wait
from contextlib import nullcontext
from contextvars import ContextVar, copy_context
from dataclasses import asdict, dataclass, field, replace
from datetime import date
from typing import Any, Literal

from mailmgr.core.llm.tools import ToolCall, ToolSpec
from mailmgr.features.qa.agents import AUTO_TOOLS, DIRECT_ONLY, MAIN
from mailmgr.features.qa.domain.calc import CalcError, evaluate, uses_date
from mailmgr.features.qa.domain.ledger import Ledger, LedgerMap
from mailmgr.features.qa.domain.limits import Budget
from mailmgr.features.qa.domain.period import PERIOD_HELP, PeriodError, resolve_period
from mailmgr.features.qa.domain.person_filter import parse_person
from mailmgr.features.qa.domain.refs import Ref, parse_ref, thread_ref
from mailmgr.features.qa.events import activity_text, trace_span
from mailmgr.features.qa.explore import (
    ASK_IMAGE,
    FIND_ATTACHMENT,
    IMAGE_NEEDS_MAIL,
    NOTE_CHARS,
    ask_image,
    explore,
    find_attachment,
    row_header,
)
from mailmgr.features.qa.filter_tools import find_people
from mailmgr.features.qa.inquiry import unreplied
from mailmgr.features.qa.main_shell import MAIN_SH, MainShell
from mailmgr.features.qa.ports import (
    Deps,
    EvidenceResult,
    MailGroup,
    MailQuery,
    MailRow,
    QaReadPort,
    RelatedThread,
    ThreadStatus,
)
from mailmgr.features.qa.report import localize_dates, mail_line
from mailmgr.features.qa.semantic_search import semantic_search
from mailmgr.features.qa.settings import EvidenceMode
from mailmgr.features.qa.shell_run import DATA_BANNER, REPEATED_ZERO_HITS
from mailmgr.features.qa.shell_run import SUMMARY_CUTS as SUMMARY_CUTS
from mailmgr.features.qa.shell_run import TOOL_RESULT_CHARS as TOOL_RESULT_CHARS
from mailmgr.features.qa.skills import SKILL_BANNER, Skill, model_skills, read_skill_spec, skill_result
from mailmgr.features.qa.thread_view import (
    CARD_ITEM_LABELS,
    card_items,
    mail_guidance,
    period,
)

GROUP_ROWS = 30
SUBAGENT_TOOLS = frozenset({"semantic_search", "explore"})
MAX_PARALLEL = 3
MAX_PARTICIPANTS = 10
batch_call_id: ContextVar[str | None] = ContextVar("qa_batch_call_id", default=None)
SHOW_ITEMS = 10
# list_mails 한 번에 보이는 최대 통 수. 짧은 줄 20개가 요약 없이 결과 한도에 든다.
LIST_LIMIT = 20
_GROUP_TITLES = {"sender": "보낸 사람별", "sender_domain": "보낸 사람 도메인별", "date": "날짜별"}


def _group_label(group: MailGroup, by: str) -> str:
    if group.name and group.key:
        return f"{group.name} <{group.key}>"
    return group.name or group.key or ("(주소 없음)" if by == "sender" else "(없음)")


def _capped(items: list[str], unit: str) -> list[str]:
    """목록 줄의 받는 사람·첨부는 10개까지 보이고 나머지는 수만 적는다."""
    return items if len(items) <= SHOW_ITEMS else [*items[:SHOW_ITEMS], f"외 {len(items) - SHOW_ITEMS}{unit}"]


# 도구 실패(규칙 14). 찾지 못한 것과 구별하고 다음 행동을 적는다.
RETRY_HINT = "한 번 더 부르거나 다른 도구로 찾고, 이 결과만으로 not_found라고 답하지 마세요"
TOOL_FAILED = f"도구 실행에 실패했습니다(찾지 못한 것이 아님). {RETRY_HINT}"
_SEARCH_FAILURES = {
    "grade": "근거 채점 모델의 응답을 받지 못했습니다",
    "grade_too_long": "후보 글이 근거 채점 모델의 입력 한도보다 길어 채점하지 못했습니다",
    "explore": "읽기·탐색 모델의 응답을 받지 못했습니다",
}
NO_NEW_CHUNKS = "새 조각 없음. 이미 받은 조각으로 답하거나, 정말 없으면 not_found로 내세요"


def _spec(name: str, description: str, properties: dict[str, Any], *required: str) -> ToolSpec:
    return ToolSpec(
        name,
        description,
        dict(type="object", properties=properties, required=list(required), additionalProperties=False),
    )


_STRING = {"type": "string", "minLength": 1, "maxLength": 2000}
_NUMBER = {"type": "integer", "minimum": 1}  # 근거 번호
_REF = {"type": "string", "minLength": 1, "maxLength": 24}  # mail:번호·thread:번호(domain/refs.py)
_PERSON = {"type": "string", "minLength": 1, "maxLength": 200}
_PERIOD = {
    "type": "string",
    "minLength": 1,
    "maxLength": 40,
    "description": "기간(PC 현지 날짜, 주는 월요일 시작). "
    "today·yesterday·this_week·last_week·this_month·last_month, "
    "-7D·-2W·-1M(그만큼 앞의 날부터 오늘까지), 2026-09-03(하루), "
    "2026-09-01~2026-09-30(양 끝 포함)·2026-09-01~(그날부터)·~2026-08-31(그날까지)",
}
_QUERY: dict[str, Any] = {
    "period": _PERIOD,
    "sender": {
        **_PERSON,
        "description": "보낸 사람 이름·주소에 든 글자(대소문자 무시), 완전한 주소면 그 주소만. me는 나. "
        "앞에 !를 붙이면 NOT: 조건에 맞는 메일 중 그 사람이 보낸 메일을 뺀다",
    },
    "recipient": {
        **_PERSON,
        "description": "받는 사람·참조 중 누구라도 이름·주소에 이 글자가 든 메일(완전한 주소면 그 주소만). "
        "me는 내가 받은 메일 전부(참조·배포 목록 포함). "
        "앞에 !를 붙이면 NOT: 조건에 맞는 메일 중 그 사람이 받는 사람·참조에 있는 메일을 뺀다",
    },
    "to": {
        **_PERSON,
        "description": "받는 사람(To) 칸만 본다. 그 사람(이름·주소 일부, 완전한 주소면 그 주소만)이 "
        "To로 받은 메일(참조 제외). me는 나. "
        "앞에 !를 붙이면 NOT: 그 사람이 To로 받지 않은 메일",
    },
    "has_attachment": {
        "type": "boolean",
        "description": "true면 첨부 파일이 있는 메일, false면 없는 메일. 본문에 넣은 이미지는 첨부가 아니다",
    },
    "domains": {
        "type": "array",
        "minItems": 1,
        "maxItems": 5,
        "items": {"type": "string", "minLength": 3, "maxLength": 253},
        "description": "주소 @ 뒤 도메인 전체(예: abc.co.kr, 하위 도메인은 따로 넣는다). 여러 개면 하나라도. "
        "이것만 주면 그 도메인과 오간 메일 전부. "
        "sender=me와 함께면 받는 사람·참조의, recipient=me와 함께면 보낸 사람의 도메인",
    },
}
SUBMIT = _spec(
    "submit_answer",
    "최종 답변. 모든 사실 단위 끝에 [근거 번호]. 단독으로 호출한다",
    {
        "answer": {"type": "string", "maxLength": 30000},
        "not_found": {"type": "array", "maxItems": 5, "items": {"type": "string", "maxLength": 40}},
    },
    "answer",
    "not_found",
)
# 메인 도구 정의. 순서는 agents.MAIN이 정한다(이 묶음의 순서는 쓰지 않는다).
_MAIN_DEFINITIONS = (
    _spec(
        "semantic_search",
        "메일 본문(첨부는 in_attachments)을 하이브리드 검색해 실제 근거 문장을 찾는다. "
        "관련 후보가 없으면 코드가 검색어를 바꾸거나 조건을 풀어 다시 찾는다",
        {
            "query": {
                **_STRING,
                "description": "찾을 내용. 질문의 대상(차종·문서명·사람·기관)과 찾는 값을 함께 넣는다. "
                "짧은 낱말 하나만 넣지 않는다",
            },
            "period": {
                **_PERIOD,
                "description": "메일을 보내거나 받은 시기를 질문이 정할 때만 넣는다"
                "(예: 이번 달 들어온 메일, 지난달 요청, 작년 하반기 메일). "
                "회의·마감·시험 날짜처럼 메일 내용 속 날짜는 넣지 않는다"
                "(그 메일은 보통 더 먼저 왔다). 질문에 시기가 없으면 넣지 않는다. "
                "기간(PC 현지 날짜, 주는 월요일 시작). "
                "today·yesterday·this_week·last_week·this_month·last_month, "
                "2026-09-03(하루), 2026-09-01~2026-09-30(양 끝 포함)·"
                "2026-09-01~(그날부터)·~2026-08-31(그날까지)",
            },
            **{name: _QUERY[name] for name in ("sender", "recipient", "to")},
            "in_attachments": {
                "type": "boolean",
                "default": False,
                "description": "true면 첨부 파일(문서·표·장표) 내용도 찾는다. 첨부 문서에 있을 내용이면 true",
            },
        },
        "query",
    ),
    _spec(
        "explore",
        "메일·스레드·첨부에서 근거를 직접 찾고 읽는다. 찾는 범위는 등재 메일 전체다(기록 전용 메일은 없다)",
        {
            "task": {
                **_STRING,
                "description": "찾거나 확인할 내용. 찾는 값과 대상(차종·문서명·사람·기관)을 함께 적는다",
            },
            "start_from": {
                "type": "array",
                "items": _REF,
                "maxItems": 5,
                "description": "출발점 메일 0~5개. mail:번호 또는 thread:번호(그 스레드의 마지막 메일). "
                "힌트일 뿐 이 메일 밖에서도 찾는다",
            },
        },
        "task",
    ),
    _spec(
        "list_mails",
        "조건으로 메일을 골라 몇 통인지와 목록(한 쪽 20통까지)을 본다. "
        "개수를 묻는 질문은 결과 첫 줄의 전체 수로 답하고, 여러 인자는 모두 만족하는 메일만 남긴다. "
        '예) 참조·배포 목록처럼 나를 직접 넣지 않은 받은 메일: recipient="me", to="!me" / '
        '김 책임이 참조로만 들어간 메일: recipient="김", to="!김" / '
        '지난주 업체에 보낸 첨부 메일: sender="me", domains=["abc.co.kr"], has_attachment=true, '
        'period="last_week". '
        "각 메일 목록은 요약을 포함하며 근거는 원문을 참고한다",
        {
            **_QUERY,
            "subject": {
                "type": "array",
                "minItems": 1,
                "maxItems": 5,
                "items": {"type": "string", "minLength": 1, "maxLength": 100},
                "description": "제목에 든 낱말(대소문자 무시). 여러 개면 하나라도 든 메일",
            },
            "show": {
                "type": "array",
                "items": {"type": "string", "enum": ["recipients", "attachments"]},
                "description": "recipients는 받는 사람·참조·숨은 참조, "
                "attachments는 첨부 파일 이름을 줄마다 붙인다",
            },
            "group_by": {
                "type": "string",
                "enum": ["sender", "sender_domain", "date"],
                "description": "목록 대신 묶음별 메일 수만 보인다. "
                "sender는 보낸 사람 주소, sender_domain은 보낸 사람 도메인, date는 현지 날짜별",
            },
            "order": {
                "type": "string",
                "enum": ["newest", "oldest"],
                "default": "newest",
                "description": "newest는 최신부터(기본), oldest는 오래된 것부터",
            },
            "offset": {
                "type": "integer",
                "minimum": 0,
                "maximum": 100000,
                "default": 0,
                "description": "잘린 목록에 안내된 다음 쪽 값",
            },
        },
    ),
    _spec(
        "find_people",
        "이름·부서·직함·기관·주소 일부로 메일에 나온 사람을 찾아 주소, 기관·부서·직함, 그 사람이 최근 보낸 "
        "스레드와 가장 많이 보낸 스레드를 본다. 찾은 주소는 다른 도구의 "
        "사람 조건(sender·recipient·to)에 그대로 넣고, 동명이인은 주소로 가린다",
        {
            "query": {
                "type": "string",
                "minLength": 1,
                "maxLength": 100,
                "description": "찾을 말. 이름(이수연), 부서·직함(PE팀 팀장), 기관(한결), 주소 일부(suyeon). "
                "여러 낱말이면 함께 맞는 사람부터",
            },
        },
        "query",
    ),
    _spec(
        "thread_status",
        "스레드 개요(overview), 보낸 순서의 메일(mails), 카드 항목의 원문 근거(items)를 본다. "
        "요약은 안내용이다",
        {
            "id": {**_REF, "description": "mail:번호(그 메일이 든 스레드) 또는 thread:번호"},
            "view": {"type": "string", "enum": ["overview", "mails", "items"], "default": "overview"},
        },
        "id",
    ),
    MAIN_SH,
    _spec(
        "plan",
        "질문이 묻는 항목을 하위 질문 목록으로 적고, 찾았거나 not_found로 보낼 항목은 done으로 고친다. "
        "부를 때마다 목록 전체를 다시 쓴다. 목록은 작업 메모라 근거 번호가 없으며 답에 인용하거나 "
        "사실로 옮겨 쓰지 않는다. done이 아닌 항목이 남은 채 답을 내면 한 번 되돌아온다",
        {
            "items": {
                "type": "array",
                "minItems": 1,
                "maxItems": 8,
                "items": {
                    "type": "object",
                    "properties": {
                        "text": {"type": "string", "minLength": 1, "maxLength": 120},
                        "done": {"type": "boolean"},
                    },
                    "required": ["text", "done"],
                    "additionalProperties": False,
                },
            }
        },
        "items",
    ),
    _spec(
        "calculate",
        '숫자·날짜 식을 계산한다. +-*/ // % **, sum·min·max·round·abs, date("YYYY-MM-DD")·days(n)·weeks(n)·'
        'weekday(d)·next_weekday(d, "목", weeks_ahead=0). sources는 입력 값이 나온 근거 번호',
        {
            "expression": {"type": "string", "minLength": 1, "maxLength": 200},
            "sources": {"type": "array", "maxItems": 10, "items": _NUMBER},
        },
        "expression",
        "sources",
    ),
    FIND_ATTACHMENT,
    ASK_IMAGE,
    _spec(
        "list_unreplied",
        "나에게 온 미회신 문의를 조회한다",
        {
            "days": {"type": "integer", "minimum": 1, "maximum": 365, "default": 30},
            "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 50},
        },
    ),
    SUBMIT,
)
RECALL = _spec(
    "recall",
    "근거 번호로 장부에서 원문을 다시 본다",
    {"numbers": {"type": "array", "minItems": 1, "maxItems": 8, "items": _NUMBER}},
    "numbers",
)
# 이름 → 정의. 커스텀 도구도 여기에 정의를 넣고 agents.MAIN에 이름을 넣는다.
MAIN_DEFINITIONS: dict[str, ToolSpec] = {spec.name: spec for spec in (*_MAIN_DEFINITIONS, RECALL)}
DIRECT_SEARCH = replace(
    MAIN_DEFINITIONS["semantic_search"],
    description="검색 후보 원문을 돌려준다. 질문과 관련된 후보만 골라 그 번호로 인용한다",
)


def main_specs(
    evidence_mode: EvidenceMode, skills: Sequence[Skill], off: frozenset[str] = frozenset()
) -> tuple[ToolSpec, ...]:
    """메인이 이번 호출에 쓰는 도구. agents.MAIN 순서에서 꺼진 도구를 빼고 조건부 도구를 고른다.

    필수 도구는 꺼도 빠지지 않는다. read_skill은 켜진 스킬이 있을 때만, recall은 direct일 때만 들어간다.
    """
    off = off - MAIN.required - AUTO_TOOLS
    skills = model_skills(skills)
    specs: list[ToolSpec] = []
    for name in MAIN.names:
        if name in off or (name in DIRECT_ONLY and evidence_mode != "direct"):
            continue
        if name == "read_skill":
            if skills:
                specs.append(read_skill_spec(skills))
        elif name == "semantic_search" and evidence_mode == "direct":
            specs.append(DIRECT_SEARCH)
        else:
            specs.append(MAIN_DEFINITIONS[name])
    return tuple(specs)


MAIN_TOOLS = main_specs("grader", ())
DIRECT_TOOLS = main_specs("direct", ())


class ArgumentError(ValueError):
    """인자 검사에 걸린 이유. 모델에게 돌려줄 문구이며 받은 값은 담지 않는다."""


_TYPES: dict[str, type] = {"string": str, "integer": int, "boolean": bool, "object": dict, "array": list}
_TYPE_NAMES = {
    str: "글자",
    int: "정수",
    float: "실수",
    bool: "참거짓",
    dict: "객체",
    list: "배열",
    type(None): "null",
}
_KIND_NAMES = {
    "string": "글자여야",
    "integer": "정수여야",
    "boolean": "참거짓이어야",
    "object": "객체여야",
    "array": "배열이어야",
}


def _array_example(path: str, schema: dict[str, Any]) -> str:
    items = schema["items"]
    if "enum" in items:
        sample: list[Any] = list(items["enum"])
    elif items["type"] in ("string", "integer"):
        sample = ["값"] if items["type"] == "string" else [1]
    else:
        return ""
    return f". 예) {json.dumps(path)}: {json.dumps(sample, ensure_ascii=False)}"


def _validate(value: Any, schema: dict[str, Any], path: str = "", tool: str = "") -> None:
    def fail(reason: str) -> ArgumentError:
        return ArgumentError(f"{path}: {reason}")

    kind = schema["type"]
    expected: Any = _TYPES[kind]
    if type(value) is not expected:
        got = _TYPE_NAMES.get(type(value), "다른 형식")
        example = _array_example(path, schema) if kind == "array" else ""
        raise fail(f"{_KIND_NAMES[kind]} 합니다(받은 형식: {got}){example}")
    if "enum" in schema and value not in schema["enum"]:
        raise fail(f"{'·'.join(map(str, schema['enum']))} 중 하나여야 합니다")
    if kind == "string":
        if not schema.get("minLength", 0) <= len(value) <= schema.get("maxLength", 10000):
            raise fail(f"{schema.get('minLength', 0)}~{schema.get('maxLength', 10000)}자여야 합니다")
        if schema.get("format") == "date":
            try:
                valid = date.fromisoformat(value).isoformat() == value
            except ValueError:
                valid = False
            if not valid:
                raise fail("YYYY-MM-DD 날짜여야 합니다")
        if schema.get("pattern") and (not value.isascii() or not value.isdecimal() or int(value) < 1):
            raise fail("1 이상의 숫자 글자여야 합니다")
    if kind == "integer" and not schema.get("minimum", 0) <= value <= schema.get("maximum", 2**63 - 1):
        low = schema.get("minimum", 0)
        raise fail(
            f"{low}~{schema['maximum']} 사이여야 합니다"
            if "maximum" in schema
            else f"{low} 이상이어야 합니다"
        )
    if kind == "array":
        if not schema.get("minItems", 0) <= len(value) <= schema.get("maxItems", 100):
            raise fail(f"{schema.get('minItems', 0)}~{schema.get('maxItems', 100)}개여야 합니다")
        for i, item in enumerate(value):
            _validate(item, schema["items"], f"{path}[{i}]")
    if kind == "object":
        properties = schema["properties"]
        prefix = f"{path}." if path else ""
        for key in value:
            if key not in properties:
                owner = f"{tool}에 " if tool else ""
                raise ArgumentError(
                    f"{prefix}{key}: {owner}없는 인자입니다. 쓸 수 있는 인자: {', '.join(properties)}"
                )
        for key in schema["required"]:
            if key not in value:
                raise ArgumentError(f"{prefix}{key}: 필수 인자가 없습니다")
        for key, item in value.items():
            _validate(item, properties[key], prefix + key)


# 메일·스레드 번호를 받는 인자. 숫자·`#번호`도 받아 `mail:번호`로 고친 뒤 검사한다(예전 꼴 대비).
REF_ARGS = {"explore": "start_from", "thread_status": "id", "ask_image": "mail_id"}


def canonical_refs(call: ToolCall) -> ToolCall:
    """번호 인자를 `mail:N`·`thread:N` 글자로 고친다. 풀 수 없는 값이면 ValueError."""
    key = REF_ARGS.get(call.name)
    if key is None or key not in call.args:
        return call

    def one(value: object) -> str:
        try:
            ref = parse_ref(value)
        except ValueError:
            raise ArgumentError(f"{key}: mail:번호 또는 thread:번호여야 합니다") from None
        return f"{ref.kind}:{ref.id}"

    value = call.args[key]
    fixed = [one(v) for v in value] if isinstance(value, list) else one(value)
    return replace(call, args={**call.args, key: fixed})


def validate_call(call: ToolCall, specs: Iterable[ToolSpec] = MAIN_TOOLS) -> ToolSpec:
    spec = next((s for s in specs if s.name == call.name), None)
    if spec is None:
        raise ValueError("invalid_tool")
    _validate(canonical_refs(call).args, spec.parameters, tool=call.name)
    return spec


def _normalize_condition(value: Any) -> Any:
    if isinstance(value, str):
        return " ".join(unicodedata.normalize("NFC", value).split()).casefold()
    if isinstance(value, list):
        return [_normalize_condition(item) for item in value]
    if isinstance(value, dict):
        return {key: _normalize_condition(item) for key, item in value.items()}
    return value


def _repeat_result(numbers: Sequence[int]) -> str:
    if not numbers:
        return bounded("이미 본 결과입니다. 새로 등록된 근거가 없었습니다")
    shown = ", ".join(f"[{number}]" for number in numbers[:30])
    if len(numbers) > 30:
        shown += f" 외 {len(numbers) - 30}개"
    return bounded(f"이미 본 결과입니다. 앞 결과의 근거 번호 {shown}를 쓰세요")


_TEXT_WRAPPERS = re.compile(r"^(?:```\w*|tool_code)\s*|\s*(?:```|<unused\d+>)\s*$")
# Gemma 도구 호출 원문(`call:이름{키:<|"|>값<|"|>}`)이 연결에서 해석되지 않고 글로 오는 경우
_GEMMA_TOKENS = re.compile(r"<\|?tool_call\|?>")
_GEMMA_CALL = re.compile(r"(?:call:)?(\w+)(\{.*\})", re.DOTALL)
_GEMMA_STRING = re.compile(r'<\|"\|>(.*?)<\|"\|>', re.DOTALL)


def _gemma_call(name: str, body: str, allowed: set[str]) -> ToolCall | None:
    strings: list[str] = []

    def hold(match: re.Match[str]) -> str:
        strings.append(match[1])
        return f"\x00{len(strings) - 1}\x00"

    held = re.sub(r"([{,]\s*)(\w+)\s*:", r'\1"\2":', _GEMMA_STRING.sub(hold, body))
    restored = re.sub("\x00(\\d+)\x00", lambda m: json.dumps(strings[int(m[1])], ensure_ascii=False), held)
    try:
        args = json.loads(restored)
        if name not in allowed or not isinstance(args, dict):
            return None
        call = ToolCall(id="text-0", name=name, args=args)
        validate_call(call, DIRECT_TOOLS)
    except (ValueError, TypeError, OverflowError, RecursionError):
        return None
    return call


def text_call(text: str, allowed: Iterable[str]) -> ToolCall | None:
    """글 응답 전체가 `도구이름(인자=값, …)` 하나면 그 도구 호출.

    로컬 모델이 도구 호출을 글로 쓰는 경우를 받는다.
    """
    body = _GEMMA_TOKENS.sub("", text).strip()
    for _ in range(3):
        body = _TEXT_WRAPPERS.sub("", body).strip()
    native = _GEMMA_CALL.fullmatch(body)
    if native:
        return _gemma_call(native[1], native[2], set(allowed))
    try:
        node = ast.parse(body, mode="eval").body
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "print":
            node = node.args[0] if len(node.args) == 1 and not node.keywords else node
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)) or node.args:
            return None
        if node.func.id not in set(allowed) or any(k.arg is None for k in node.keywords):
            return None
        args = {str(k.arg): ast.literal_eval(k.value) for k in node.keywords}
        call = ToolCall(id="text-0", name=node.func.id, args=args)
        validate_call(call, DIRECT_TOOLS)
    except (SyntaxError, ValueError, TypeError, OverflowError, MemoryError, RecursionError):
        return None
    return call


def _chunk_title(ledger: Ledger, number: int) -> str:
    subject = ledger.get(number).header.get("subject") or "(제목 없음)"
    return " ".join(str(subject).split())


def evidence_lines(ledger: Ledger, numbers: Iterable[int], *, chunks_before: int = 0) -> list[str]:
    lines = []
    for n in numbers:
        e = ledger.get(n)
        if e.kind == "chunk" and n < chunks_before:
            lines.append(f"[{n}] 앞에서 본 조각: {_chunk_title(ledger, n)}")
            continue
        if e.kind == "query":
            lines.append(f"조회 조건 [{n}]: {e.label}")
            files = e.conditions.get("files", [])
            for file in files if isinstance(files, list) else []:
                lines.append(
                    f"첨부: {file['name']} 판 {file['ordinal']}/{file['total']}"
                    + (" 최신판" if file["is_latest"] else "")
                    + f" 처음 mail:{file['first_mail_id']}"
                )
            continue
        label = "(머리글) " if e.part == "mail_header" else ""
        lines.append(f"[{n}] {label}{json.dumps(localize_dates(e.header), ensure_ascii=False)}\n{e.text}")
    return lines


def bounded(text: str) -> str:
    prefix = DATA_BANNER + "\n"
    return prefix + text[: TOOL_RESULT_CHARS - len(prefix)]


def _thread_heading(thread: RelatedThread, number: int) -> str:
    return (
        f"- {thread_ref(thread.thread_id)} {thread.subject[:200]}"
        f" | 기간 {period(thread.first_date, thread.last.date)}"
        f" | {thread.count}통 | 마지막 [{number}]"
    )


def _scope(query: MailQuery) -> str:
    """조회 결과 머리에 붙일 풀린 기간. 기간이 없으면 빈 글."""
    if not (query.date_from or query.date_to):
        return ""
    return f"기간 {query.date_from or ''}~{query.date_to or ''}, "


def _thread_mail_heading(row: MailRow, number: int, *, last: bool) -> str:
    return ("마지막 " if last else "") + f"[{number}] " + mail_line(row_header(row), row.thread_id)


@dataclass(frozen=True)
class CallOutcome:
    text: str
    search_summary: str | None
    status: Literal["done", "failed"]
    started: float
    ended: float
    mail_ids: tuple[int, ...] = ()


@dataclass(frozen=True)
class _Prepared:
    call: ToolCall
    args: dict[str, Any]
    conditions: dict[str, object]
    dates: dict[str, str]
    normalized: dict[str, Any]
    key: tuple[str, str] | None


@dataclass(frozen=True)
class _SubagentRun:
    ledger: Ledger
    result: EvidenceResult | None
    started: float
    ended: float
    failure: str = ""


@dataclass
class _BatchCall:
    call: ToolCall
    prepared: _Prepared | None = None
    outcome: CallOutcome | None = None
    duplicate: int | None = None
    step: dict[str, object] | None = None
    numbers: tuple[int, ...] = ()


def _renumber(result: EvidenceResult, numbers: LedgerMap) -> EvidenceResult:
    trace = result.trace
    if trace is not None and "reported" in trace:
        trace = {
            **trace,
            "reported": [{**entry, "n": numbers.evidence[entry["n"]]} for entry in trace["reported"]],
        }
    return replace(
        result,
        evidence=tuple(numbers.evidence[n] for n in result.evidence),
        images=tuple(numbers.images[n] for n in result.images),
        trace=trace,
    )


# 잘린 목록에서 본 메일을 이만큼 인용하면 목록을 답의 근거로 쓴 것으로 본다(목록 대조 A2).
LIST_CITED_MIN = 2


@dataclass
class ListView:
    """조건 하나의 list_mails 쪽 목록: 첫 조회 근거 번호, 전체 수, 화면에 보인 메일, 다음 쪽 offset."""

    number: int
    total: int = 0
    shown: set[int] = field(default_factory=set)
    next_offset: int = 0


class Executor:
    def __init__(
        self,
        deps: Deps,
        ledger: Ledger,
        budget: Budget,
        check_cancel: Callable[[], None],
        *,
        evidence_mode: EvidenceMode = "grader",
        parallel: bool = False,
    ) -> None:
        self.deps, self.ledger, self.budget, self.check_cancel = deps, ledger, budget, check_cancel
        self.evidence_mode = evidence_mode
        self.parallel = parallel
        self.notices: list[str] = []
        self.steps: list[dict[str, object]] = []
        # 스킬이 있으면 read_skill을 submit_answer 바로 앞에 둔다(2026-11-29, 순서는 agents.MAIN).
        self.specs = main_specs(evidence_mode, deps.skills, deps.tools.off(MAIN.stage))
        self._read_skills: set[str] = set()
        self.search_summary: str | None = None
        # 메인 그래프가 턴마다 새 실행기를 만든다.
        self._previous_calls: dict[tuple[str, str], Sequence[int]] = {}
        self._shell = MainShell(deps.read, ledger, budget, check_cancel)
        # 마지막 하위 질문 목록 (항목 글, 다 찾았는가). 답 점검이 참고한다.
        self.plan: tuple[tuple[str, bool], ...] = ()
        # 이번 턴 list_mails 쪽 목록을 offset 뺀 조건별로 모은 것. 제출 전 목록 대조가 쓴다.
        self.list_views: dict[str, ListView] = {}
        # 마지막 _rows가 화면에 보인 줄 수(줄여서 못 보인 줄은 빼고).
        self.last_shown = 0

    def _note_list_view(
        self, conditions: Mapping[str, object], number: int, total: int, offset: int, mail_ids: list[int]
    ) -> None:
        key = json.dumps(
            {k: v for k, v in conditions.items() if k != "offset"},
            sort_keys=True,
            ensure_ascii=False,
            default=str,
        )
        view = self.list_views.setdefault(key, ListView(number))
        view.total = total
        view.shown.update(mail_ids[: self.last_shown])
        view.next_offset = max(view.next_offset, offset + self.last_shown)

    def short_lists(self, cited: set[int]) -> tuple[int, list[ListView]]:
        """잘린 목록 수와, 그중 본 메일이 답에 2통 이상 인용된 목록(목록 대조 A2, 2026-12-14)."""
        cut = [v for v in self.list_views.values() if len(v.shown) < v.total]
        return len(cut), [v for v in cut if len(cited & v.shown) >= LIST_CITED_MIN]

    def _fits(self, text: str) -> bool:
        return len(DATA_BANNER) + 1 + len(text) <= TOOL_RESULT_CHARS

    def _mail_of(self, ref: Ref, *, read: QaReadPort | None = None) -> int | None:
        """메일 번호는 그대로, 스레드 번호는 그 스레드의 가장 최근 대상 메일."""
        if ref.kind == "mail":
            return ref.id
        rows = (read if read is not None else self.deps.read).list_mails(
            MailQuery(thread_ids=(ref.id,)), limit=1
        )
        return rows[0].mail_id if rows else None

    def _thread_status(self, mail_id: int, view: str, conditions: dict[str, object]) -> str:
        self.ledger.record_search(dict(tool="thread_status", **conditions))
        status = self.deps.read.thread_status(mail_id)
        if status is None or not status.members:
            return bounded("스레드를 찾을 수 없음")
        rows = [m.row for m in status.members]
        q = self.ledger.add_query(
            "thread_status",
            conditions,
            len(rows),
            mail_ids=[r.mail_id for r in rows],
            label="스레드",
        )
        people = status.participants
        shown_people = ", ".join(people[:MAX_PARTICIPANTS])
        if len(people) > MAX_PARTICIPANTS:
            shown_people += f" 외 {len(people) - MAX_PARTICIPANTS}명"
        tid = rows[-1].thread_id
        head = f"스레드 [{q}] {thread_ref(tid)} | " if tid is not None else f"스레드 [{q}]: "
        title = (
            f"{head}{rows[0].subject[:300]} | 참여: {shown_people or '없음'}"
            f" | 기간 {period(rows[0].date, rows[-1].date)} | {len(rows)}통"
        )
        if view == "mails":
            return self._thread_mails(status, title, q + 1)
        if view == "items":
            return self._thread_items(status, title, q + 1)
        return self._thread_overview(status, title, q + 1)

    def _thread_overview(self, status: ThreadStatus, title: str, start: int) -> str:
        last = status.members[-1].row
        card = status.card
        lines = [title]
        item_counts = "항목: 카드 없음"
        if card is not None:
            card_line = f"카드 요약(안내용): {' '.join(card.summary.split())[:200]}"
            if card.stale:
                card_line += f" · 카드 이후 새 메일 {card.stale}통 — 원문으로 확인"
            lines.append(card_line)
            counts = Counter(item.kind for item in card_items(self.deps, status, self.check_cancel))
            count_line = " · ".join(f"{label} {counts[kind]}" for kind, label in CARD_ITEM_LABELS.items())
            item_counts = f"항목: {count_line} — 근거 문장은 view=items"
        guidance = mail_guidance(status).get(last.mail_id, "")
        last_line = _thread_mail_heading(last, start, last=True) + guidance
        if self._fits("\n".join([*lines, last_line])):
            lines.append(last_line)
            self.ledger.add_meta(last.mail_id, row_header(last))
            start += 1
        lines.extend((item_counts, f"메일 {len(status.members)}통 — 메일 줄은 view=mails"))

        related = status.related
        similar: tuple[RelatedThread, ...] = ()
        tid = last.thread_id
        if card is not None and tid is not None:
            similar = self.deps.search.similar_threads(
                tid,
                exclude=tuple(t.thread_id for t in related),
                limit=2,
            )
        if not related and not similar:
            lines.append("관련 스레드 없음")
        for i, thread in enumerate((*related, *similar)):
            line = _thread_heading(thread, start + i)
            if i >= len(related):
                line += " · 내용이 비슷함(다른 건일 수 있음)"
            additions = [line] if i else ["관련 스레드:", line]
            if not self._fits("\n".join([*lines, *additions])):
                break
            lines.extend(additions)
            self.ledger.add_meta(thread.last.mail_id, row_header(thread.last))
        return bounded("\n".join(lines))

    def _thread_mails(self, status: ThreadStatus, title: str, start: int) -> str:
        rows = [m.row for m in status.members]
        guidance = mail_guidance(status)

        def render(keep: list[int], *, summaries: bool) -> str:
            lines = [title]
            if len(keep) < len(rows) and (tid := rows[-1].thread_id) is not None:
                # 이 보기는 쪽 넘기기가 없으므로 원문이 다 있는 곳을 알린다(목록 대조 A1, 2026-12-14).
                lines.append(
                    f"전체 {len(rows)}통 중 {len(keep)}통만 보임({len(rows) - len(keep)}통 생략)"
                    f" — 모든 메일은 threads/t-{tid:06d}.md에 있다"
                )
            numbers = {rows[index].mail_id: n for n, index in enumerate(keep, start)}
            next_index = 0
            for index in keep:
                if index > next_index:
                    lines.append(f"외 {index - next_index}통")
                next_index = index + 1
                member = status.members[index]
                row = member.row
                line = _thread_mail_heading(row, numbers[row.mail_id], last=index == len(rows) - 1)
                parent = member.parent_mail_id
                if (
                    parent is not None
                    and parent in numbers
                    and (index == 0 or rows[index - 1].mail_id != parent)
                ):
                    line += f" (회신 대상 [{numbers[parent]}])"
                if summaries:
                    line += guidance.get(row.mail_id, "")
                lines.append(line)
            return "\n".join(lines)

        # 근거 번호는 남길 줄부터 정한 뒤 화면과 장부에 같은 순서로 붙인다.
        keep = list(range(len(rows)))
        text = render(keep, summaries=True)
        if not self._fits(text):
            text = render(keep, summaries=False)
        if len(rows) > 5 and not self._fits(text):
            keep = [0, 1, *keep[-3:]]
            text = render(keep, summaries=False)
        # 비정상적으로 긴 머리글도 줄 전체가 들어갈 때만 장부에 올린다.
        while keep and not self._fits(text):
            keep.pop(0)
            text = render(keep, summaries=False)
        for index in keep:
            row = rows[index]
            self.ledger.add_meta(row.mail_id, row_header(row))
        return bounded(text)

    def _thread_items(self, status: ThreadStatus, title: str, start: int) -> str:
        items = card_items(self.deps, status, self.check_cancel)
        if not items:
            return bounded(f"{title}\n항목 없음")

        def render(omitted: int) -> str:
            lines = [title, "항목:"]
            lines.extend(f"[{n}] {item.display}" for n, item in enumerate(items[omitted:], start))
            if omitted:
                lines.append(f"항목 외 {omitted}개")
            return "\n".join(lines)

        omitted = 0
        text = render(omitted)
        while omitted < len(items) and not self._fits(text):
            omitted += 1
            text = render(omitted)
        for item in items[omitted:]:
            self.ledger.add_passage(item.row.mail_id, item.body, item.quote, header=row_header(item.row))
        return bounded(text)

    def _calculate(self, expression: str, sources: list[int]) -> str:
        unknown = [n for n in sources if n not in self.ledger.numbers]
        if unknown:
            return bounded(f"장부에 없는 근거 번호입니다: {unknown}")
        if not sources and not uses_date(expression):
            return bounded(
                "입력 값이 나온 근거 번호를 sources에 넣으세요. "
                "근거 번호 없이 받는 것은 date(...)에서 시작하는 날짜 계산뿐입니다"
            )
        try:
            result = evaluate(expression)
        except CalcError as error:
            return bounded(f"계산하지 않음: {error}")
        expression = " ".join(expression.split())
        n = self.ledger.add_calculation(expression, result, sources)
        cited = ", ".join(f"[{s}]" for s in dict.fromkeys(sources)) or "없음"
        return bounded(f"[{n}] 계산: {expression} = {result} (입력 근거 {cited})")

    def _evidence(self, result: EvidenceResult, *, first_new_chunk: int | None = None) -> str:
        self.notices.extend(result.notices)
        lines = evidence_lines(self.ledger, result.evidence, chunks_before=first_new_chunk or 0)
        for n in result.images:
            image = self.ledger.image(n)
            lines.append(f"이미지 {n}: mail:{image.mail_id} {image.description}")
        failure = _SEARCH_FAILURES.get(result.failed)
        if failure and not lines:
            lines.append(f"근거 찾기에 실패했습니다(찾지 못한 것이 아님): {failure}. {RETRY_HINT}")
        elif failure:
            lines.append(f"주의: {failure}. 위 근거까지만 찾았고 나머지는 찾지 못한 것이 아님")
        if not lines:
            lines.append("근거 없음. 찾아본 조건: " + json.dumps(self.ledger.searched, ensure_ascii=False))
        text = "\n".join(lines)
        footer = f"\n다시 검색 사용: {self.ledger.research_used}"
        note = " ".join(result.note.split())[:NOTE_CHARS].rstrip()
        if note:
            footer = f"\n읽기·탐색 메모(근거 아님, 인용하지 않음): {note}" + footer
        if first_new_chunk is None:
            if note:
                room = TOOL_RESULT_CHARS - len(DATA_BANNER) - 1 - len(footer)
                text = text[:room]
            return bounded(text + footer)
        if not any(n >= first_new_chunk and self.ledger.get(n).kind == "chunk" for n in result.evidence):
            footer += "\n" + NO_NEW_CHUNKS
        return DATA_BANNER + "\n" + text + footer

    def _search_summary(self, numbers: tuple[int, ...], first_number: int) -> str | None:
        chunks = [n for n in numbers if self.ledger.get(n).kind == "chunk"]
        if not any(n >= first_number for n in chunks):
            return None
        titles = dict.fromkeys(_chunk_title(self.ledger, n) for n in chunks)
        first, last = min(numbers), max(numbers)
        ids = (
            f"{first}~{last}"
            if first < last and len(numbers) == last - first + 1
            else ", ".join(str(n) for n in sorted(numbers))
        )
        return f"[근거 {ids}: {' · '.join(titles)}] 조각 글 생략, recall로 다시 볼 수 있음"

    def _recall(self, numbers: list[int]) -> str:
        known = self.ledger.numbers
        lines = []
        for n in dict.fromkeys(numbers):
            if n not in known:
                lines.append(f"[{n}] 등록된 근거가 없습니다")
                continue
            entry = self.ledger.get(n)
            if entry.kind == "query":
                lines.append(f"[{n}] {entry.label}: {entry.count}건")
                lines.append(json.dumps(entry.conditions, ensure_ascii=False))
                if entry.text:
                    lines.append(entry.text)
                lines.extend(
                    mail_line(row_header(row), row.thread_id) for row in self.deps.read.rows(entry.mail_ids)
                )
            elif entry.kind == "calculation":
                lines.append(f"[{n}] 계산: {entry.conditions['expression']} = {entry.conditions['result']}")
            else:
                lines.extend(evidence_lines(self.ledger, (n,)))
        return DATA_BANNER + "\n" + "\n".join(lines)

    def _details(self, mail_ids: list[int], show: set[str]) -> dict[int, dict[str, list[str]]]:
        result: dict[int, dict[str, list[str]]] = {}
        for mid, detail in self.deps.read.mail_details(mail_ids).items():
            extra: dict[str, list[str]] = {}
            if "recipients" in show:
                for key, people in (("to", detail.to), ("cc", detail.cc), ("bcc", detail.bcc)):
                    if people:
                        names = [f"{name} <{address}>" if name else address for name, address in people]
                        extra[key] = _capped(names, "명")
            if "attachments" in show and detail.attachments:
                extra["attachments"] = _capped(list(detail.attachments), "개")
            result[mid] = extra
        return result

    def _group_mails(self, query: MailQuery, conditions: dict[str, object], by: str) -> str:
        groups = self.deps.read.group_mails(query, by)
        total = self.deps.read.count_mails(query)
        labels = [(_group_label(g, by), g.count) for g in groups]
        title = f"{_scope(query)}전체 {total}통 · {_GROUP_TITLES[by]} {len(groups)}묶음"
        shown = labels[:GROUP_ROWS]
        while True:
            rest = len(labels) - len(shown)
            lines = [f"{label}: {count}통" for label, count in shown] + ([f"외 {rest}묶음"] if rest else [])
            if not shown or self._fits("\n".join(["조회 조건 [0000]: " + title, *lines])):
                break
            shown = shown[:-1]
        n = self.ledger.add_query(
            "list_mails",
            {**conditions, "group_by": by, "groups": [[label, count] for label, count in shown]},
            total,
            label="묶어 세기",
        )
        return bounded("\n".join([f"조회 조건 [{n}]: {title}", *lines]))

    def _rows(
        self,
        rows: list[MailRow],
        query_number: int,
        files: list[tuple[str, ...]] | None = None,
        *,
        similar: bool = False,
        total: int | None = None,
        offset: int = 0,
        extras: dict[int, dict[str, list[str]]] | None = None,
        scope: str = "",
        note: str = "",
    ) -> str:
        """메일 줄 목록. total을 주면 쪽 목록이며 보인 줄 기준 범위와 다음 쪽 offset을 알려 준다.

        note는 목록 끝에 붙는 안내 한 줄이며 줄을 줄일 때도 남는다.
        """
        self.last_shown = 0
        if not rows and total is not None:
            return bounded(f"조회 조건 [{query_number}], {scope}전체 {total}통 중 보일 메일 없음")
        heads = []
        for i, row in enumerate(rows):
            # show로 붙인 받는 사람·첨부는 머리글에 넣어 근거 확인이 그 메일 정보로 확인하게 한다.
            header = {**row_header(row), **(extras or {}).get(row.mail_id, {})}
            n = self.ledger.add_meta(row.mail_id, header)
            attached = f" 첨부: {', '.join(files[i][:5])}" if files and files[i] else ""
            if similar:
                # 이름 벡터로 찾은 줄은 모델이 맞는 파일인지 판단하게 표시한다.
                attached += " (비슷한 이름)"
            heads.append(f"[{n}] " + mail_line(header, row.thread_id) + attached)
        summaries = [row.summary or "" for row in rows]

        def render(count: int, summary_chars: int) -> str:
            lines = [
                head + (f" 요약(안내용): {text[:summary_chars]}" if summary_chars and text else "")
                for head, text in zip(heads[:count], summaries[:count], strict=True)
            ]
            if total is None:
                rest = len(rows) - count
                return (
                    f"조회 조건 [{query_number}], {len(rows)}통\n"
                    + "\n".join(lines)
                    + (f"\n외 {rest}통" if rest else "")
                    + (f"\n{note}" if note else "")
                )
            rest = total - offset - count
            page = f"전체 {total}통 중 {offset + 1}~{offset + count}번째" if count else f"전체 {total}통"
            more = ""
            if rest > 0:
                # 잘렸으면 머리에도 알린다. 줄이 많으면 모델이 끝 줄을 놓쳤다(목록 대조 A1, 2026-12-14).
                page += f"(다음 쪽 있음: offset {offset + count}, 남은 {rest}통)"
                more = f"\n외 {rest}통 — 다음 쪽은 offset {offset + count}"
            return f"조회 조건 [{query_number}], {scope}{page}\n" + "\n".join(lines) + more

        for summary_chars in SUMMARY_CUTS:
            if self._fits(text := render(len(rows), summary_chars)):
                self.last_shown = len(rows)
                return bounded(text)
        count = len(rows) - 1
        while count > 0 and not self._fits(render(count, 0)):
            count -= 1
        self.last_shown = count
        return bounded(render(count, 0))

    def _prepare(self, call: ToolCall) -> _Prepared | str:
        try:
            call = canonical_refs(call)
            spec = validate_call(call, self.specs)
        except ArgumentError as error:
            return bounded(f"도구 인자가 올바르지 않습니다: {error}")
        except (ValueError, TypeError, OverflowError):
            return bounded("도구 인자가 올바르지 않습니다")
        args = call.args
        dates: dict[str, str] = {}
        if "period" in args:
            # 기간 표현을 기준 시각의 날짜로 풀어 포트·검색에는 지금처럼 date_from·date_to로 넘긴다.
            today = self.deps.now().date()
            try:
                start, end = resolve_period(args["period"], today)
            except PeriodError:
                return bounded(f"period 값이 올바르지 않습니다. {PERIOD_HELP}")
            dates = {key: value for key, value in (("date_from", start), ("date_to", end)) if value}
            args = {key: value for key, value in args.items() if key != "period"} | dates
        conditions: dict[str, object] = {**call.args, **dates}
        key = None
        normalized: dict[str, Any] = {}
        if call.name not in {"plan", "submit_answer"}:
            defaults = {
                name: prop["default"]
                for name, prop in spec.parameters["properties"].items()
                if "default" in prop
            }
            normalized = args if call.name == MAIN_SH.name else _normalize_condition(defaults | args)
            if call.name == "semantic_search":
                conditions.setdefault("in_attachments", defaults["in_attachments"])
            key = (call.name, json.dumps(normalized, ensure_ascii=False, sort_keys=True))
        return _Prepared(call, args, conditions, dates, normalized, key)

    def _mode_record(self, name: str) -> dict[str, str]:
        return {"mode": self.evidence_mode} if name == "semantic_search" else {}

    def _read_skill(self, name: str) -> str:
        """스킬 본문은 지침이라 근거 장부에 넣지 않는다. 같은 턴 두 번째부터는 본문을 다시 주지 않는다."""
        repeated = name in self._read_skills
        self.mark_read_skill(name)
        self.steps.append(dict(tool="read_skill", conditions={"name": name}, repeated=repeated, seconds=0))
        if repeated:
            return f"{SKILL_BANNER}\n이미 읽은 스킬입니다. 앞에서 받은 절차를 따르세요."
        skill = next(s for s in self.deps.skills if s.name == name)
        return skill_result(skill, TOOL_RESULT_CHARS)

    def mark_read_skill(self, name: str) -> None:
        self._read_skills.add(name)

    def keep_read_skills(self, names: Iterable[str]) -> None:
        self._read_skills.intersection_update(names)

    def _repeat(self, prepared: _Prepared, numbers: Sequence[int], *, same_response: bool = False) -> str:
        name = prepared.call.name
        direct_search = name == "semantic_search" and self.evidence_mode == "direct"
        self.steps.append(
            dict(
                tool=name,
                conditions=prepared.normalized,
                repeated=True,
                seconds=0,
                **self._mode_record(name),
                **({"numbers": []} if direct_search else {}),
            )
        )
        text = _repeat_result(numbers)
        if same_response:
            text = bounded(
                "같은 응답의 앞 호출과 같은 조건입니다. 그 결과의 근거 번호를 쓰세요.\n"
                + text.removeprefix(DATA_BANNER + "\n")
            )
        if name == MAIN_SH.name and prepared.args["command"] in self._shell.zero_commands:
            text += f"\n{REPEATED_ZERO_HITS}"
        return f"{text}\n{NO_NEW_CHUNKS}" if direct_search else text

    def _subagent(self, prepared: _Prepared, ledger: Ledger) -> EvidenceResult:
        scope = self.deps.subagent_scope if ledger is not self.ledger else None
        with scope() if scope is not None else nullcontext(self.deps) as deps:
            if (emit := self.deps.activity) is not None:
                deps = replace(
                    deps,
                    activity=lambda event: emit({**event, "parent_id": prepared.call.id}),
                    observe_activity_mails=self.deps.observe_activity_mails,
                )
            shared: dict[str, Any] = dict(
                deps=deps, ledger=ledger, budget=self.budget, check_cancel=self.check_cancel
            )
            args = prepared.args
            if prepared.call.name == "semantic_search":
                result = semantic_search(**args, **shared, evidence_mode=self.evidence_mode)
            # 모델에 보이는 start_from(mail:·thread: 번호)을 explore()의 시작 메일 번호로 푼다.
            elif "start_from" in args:
                starts = [self._mail_of(parse_ref(v), read=deps.read) for v in args["start_from"]]
                result = explore(
                    task=args["task"], mail_ids=[m for m in dict.fromkeys(starts) if m is not None], **shared
                )
            else:
                result = explore(**args, **shared)
            activity_text(deps.activity, result.note)
            if deps.activity is not None:
                deps.activity(
                    dict(
                        type="subagent_result",
                        status="done",
                        summary={"evidence_count": len(result.evidence)},
                    )
                )
            return result

    def _finish(
        self,
        prepared: _Prepared,
        result: EvidenceResult,
        first_number: int,
        started: float,
        *,
        forced: bool = False,
        ended: float | None = None,
    ) -> str:
        name = prepared.call.name
        direct_search = name == "semantic_search" and self.evidence_mode == "direct"
        text = self._evidence(result, first_new_chunk=first_number if direct_search else None)
        extra_record: dict[str, object] = {}
        if direct_search:
            self.search_summary = self._search_summary(result.evidence, first_number)
        if name == "explore" and result.trace is not None:
            extra_record["explore"] = dict(result.trace)
        if ended is None:
            self.check_cancel()
        else:
            extra_record.update(parallel=True, started_s=round(started, 3), ended_s=round(ended, 3))
        self._record(
            prepared,
            prepared.conditions,
            first_number,
            started,
            numbers=result.evidence if direct_search else None,
            extra_record=extra_record,
            forced=forced,
            ended=ended,
        )
        return text

    def execute(self, call: ToolCall, *, forced: bool = False) -> str:
        self.check_cancel()
        self.search_summary = None
        started = self.budget.elapsed
        prepared = self._prepare(call)
        if call.name == "read_skill" and self.deps.activity is not None:
            self.deps.activity(
                dict(
                    type="skill_activated",
                    id=call.id,
                    invocation="automatic",
                    status="failed" if isinstance(prepared, str) else "done",
                )
            )
        if isinstance(prepared, str):
            return prepared
        if prepared.call.name == "read_skill":
            return self._read_skill(prepared.args["name"])
        if prepared.key is not None and (previous := self._previous_calls.get(prepared.key)) is not None:
            return self._repeat(prepared, previous)
        first_number = self.ledger.next_number
        if prepared.call.name in SUBAGENT_TOOLS:
            result = self._subagent(prepared, self.ledger)
            return self._finish(prepared, result, first_number, started, forced=forced)
        return self._execute_main(prepared, first_number, started, forced=forced)

    def _execute_main(self, prepared: _Prepared, first_number: int, started: float, *, forced: bool) -> str:
        call, args, conditions = prepared.call, prepared.args, prepared.conditions
        extra_record: dict[str, object] = {}
        shell_numbers: tuple[int, ...] | None = None
        shared: dict[str, Any] = dict(
            deps=self.deps, ledger=self.ledger, budget=self.budget, check_cancel=self.check_cancel
        )
        if call.name == "recall":
            text = self._recall(args["numbers"])
        elif call.name == "list_unreplied":
            result = unreplied(**args, **shared)
            self.notices.extend(result.notices)
            warning = (
                f"주의: 후보 {result.unchecked}통은 문의 판정 모델의 응답을 받지 못해 확인하지 못했습니다. "
                "목록이 전부가 아닐 수 있습니다(빠진 메일이 문의가 아닌 것이 아님)"
                if result.unchecked
                else ""
            )
            text = (
                self._rows(list(result.rows), result.evidence[0], note=warning)
                if result.evidence
                else bounded("내 주소가 없습니다")
            )
        elif call.name == "find_attachment":
            attachment = find_attachment(
                self.deps, self.ledger, args["name"], args.get("order", "oldest"), args.get("limit", 20)
            )
            text, conditions = bounded(attachment.text), attachment.conditions
        elif call.name == "ask_image":
            image_ref = parse_ref(args["mail_id"])
            if image_ref.kind != "mail":
                text = bounded(IMAGE_NEEDS_MAIL)
            else:
                answer = ask_image(
                    image_ref.id, args["question"], self.deps, self.ledger, self.budget, self.check_cancel
                )
                text = bounded(answer.text)
        elif call.name == "thread_status":
            view = args.get("view", "overview")
            target = parse_ref(args["id"])
            mail_id = self._mail_of(target)
            conditions = {"thread_id": target.id} if target.kind == "thread" else {}
            conditions |= {"mail_id": mail_id, "view": view}
            text = (
                self._thread_status(mail_id, view, conditions)
                if mail_id
                else bounded("스레드를 찾을 수 없음")
            )
        elif call.name == MAIN_SH.name:
            shell_result = self._shell.execute(call)
            text, shell_numbers = shell_result.text, shell_result.evidence
            if shell_result.repeated:
                extra_record["repeated"] = True
        elif call.name == "find_people":
            raw, conditions = find_people(self.deps, self.ledger, args["query"], self._fits)
            text = bounded(raw)
        elif call.name == "plan":
            self.plan = tuple((" ".join(i["text"].split()), i["done"]) for i in args["items"])
            lines = [f"{n}. {'☑' if done else '☐'} {item}" for n, (item, done) in enumerate(self.plan, 1)]
            text = bounded("하위 질문 목록(작업 메모, 인용하지 않음)\n" + "\n".join(lines))
        elif call.name == "calculate":
            text = self._calculate(args["expression"], args["sources"])
        elif call.name == "list_mails":
            query = MailQuery(
                date_from=args.get("date_from"),
                date_to=args.get("date_to"),
                sender=args.get("sender"),
                recipient=args.get("recipient"),
                to=args.get("to"),
                has_attachment=args.get("has_attachment"),
                domains=tuple(args.get("domains", ())),
                subject=tuple(args.get("subject", ())),
            )
            query_conditions = asdict(query)
            query_conditions.pop("cc")  # 참조만 보는 조건은 도구에 없다(2026-11-28 사용자 결정).
            # 메일·스레드 번호 범위는 도구 인자에서 뺐다(2026-11-29 사용자 결정). 빈 칸은 남기지 않는다.
            for name in ("domains", "subject", "mail_ids", "thread_ids"):
                if values := query_conditions.pop(name):
                    query_conditions[name] = list(values)
            people = (query.sender, query.recipient, query.to)
            if any((person := parse_person(value)) and person.me for value in people):
                # 근거 확인이 me가 누구인지 알도록 내 주소를 조건에 함께 남긴다.
                query_conditions["me"] = list(self.deps.read.identity().addresses)
            self.ledger.record_search(dict(tool=call.name, **query_conditions))
            if group_by := args.get("group_by"):
                text = self._group_mails(query, query_conditions, group_by)
            else:
                offset = args.get("offset", 0)
                rows = self.deps.read.list_mails(
                    query,
                    newest_first=args.get("order", "newest") == "newest",
                    limit=LIST_LIMIT,
                    offset=offset,
                )
                # 50통에서 잘려도 전체 수를 알려 목록이 다 찼다고 답하지 않게 한다.
                total = self.deps.read.count_mails(query)
                if offset:
                    query_conditions["offset"] = offset
                n = self.ledger.add_query(
                    call.name,
                    query_conditions,
                    total,
                    mail_ids=[r.mail_id for r in rows],
                    mailbox_filter=self.deps.read.mailbox_filter(query),
                    label="메일 목록",
                )
                show = set(args.get("show", ()))
                extras = self._details([r.mail_id for r in rows], show) if show and rows else None
                text = self._rows(rows, n, total=total, offset=offset, extras=extras, scope=_scope(query))
                self._note_list_view(query_conditions, n, total, offset, [r.mail_id for r in rows])
        else:
            text = bounded("submit_answer는 단독으로 호출하세요")
        self.check_cancel()
        self._record(
            prepared,
            conditions,
            first_number,
            started,
            numbers=shell_numbers,
            extra_record=extra_record,
            forced=forced,
        )
        return text

    def _record(
        self,
        prepared: _Prepared,
        conditions: dict[str, object],
        first_number: int,
        started: float,
        *,
        numbers: Sequence[int] | None,
        extra_record: dict[str, object],
        forced: bool,
        ended: float | None = None,
    ) -> None:
        call = prepared.call
        evidence_count = self.ledger.next_number - 1
        if prepared.key is not None:
            self._previous_calls[prepared.key] = (
                numbers if numbers is not None else range(first_number, evidence_count + 1)
            )
        end = self.budget.elapsed if ended is None else ended
        self.steps.append(
            dict(
                tool=call.name,
                # 도구가 조건을 새로 만들어도 모델이 넣은 period 표현은 함께 남긴다.
                conditions={**conditions, "period": call.args["period"]} if prepared.dates else conditions,
                seconds=round(end - started, 3),
                evidence_count=evidence_count,
                # 이 호출이 새로 등록한 근거 번호 범위(진단용, 답에 쓰지 않음). 없으면 빈 목록.
                numbers=[first_number, evidence_count] if first_number <= evidence_count else [],
                research_count=self.ledger.research_used,
                **self._mode_record(call.name),
                **extra_record,
                **({"forced": True} if forced else {}),
            )
        )

    def failure_text(self, error: Exception) -> str:
        """실행 중 예외가 난 호출의 결과. 예외 내용은 담지 않는다."""
        if isinstance(error, TimeoutError) and self.budget.time_left() <= 0:
            return bounded("실행 시간 한도에 도달했습니다")
        return bounded(TOOL_FAILED)

    def _run_subagent(self, prepared: _Prepared, ledger: Ledger) -> _SubagentRun:
        started = self.budget.elapsed
        try:
            self.check_cancel()
            if self.budget.time_left() <= 0:
                raise TimeoutError("qa_budget")
            result = self._subagent(prepared, ledger)
            self.check_cancel()
        except InterruptedError:
            raise
        except Exception as error:
            return _SubagentRun(ledger, None, started, self.budget.elapsed, self.failure_text(error))
        return _SubagentRun(ledger, result, started, self.budget.elapsed)

    def _execute_outcome(self, call: ToolCall) -> CallOutcome:
        started = self.budget.elapsed
        seen = self.ledger.mark()
        text = self.execute(call)
        return CallOutcome(
            text,
            self.search_summary,
            "done",
            started,
            self.budget.elapsed,
            tuple(self.ledger.mails_since(seen)),
        )

    def _execute_batch_main(self, entry: _BatchCall) -> None:
        offset, started = len(self.steps), self.budget.elapsed
        token = batch_call_id.set(entry.call.id)
        span_token = trace_span.set(f"t:{entry.call.id}")
        try:
            if self.budget.time_left() <= 0:
                raise TimeoutError("qa_budget")
            entry.outcome = self._execute_outcome(entry.call)
        except InterruptedError:
            raise
        except Exception as error:
            entry.outcome = CallOutcome(
                self.failure_text(error), None, "failed", started, self.budget.elapsed
            )
        finally:
            trace_span.reset(span_token)
            batch_call_id.reset(token)
        # 메인 장부는 즉시 갱신하고, 단계는 나중에 원래 호출 위치에 넣는다.
        if len(self.steps) > offset:
            entry.step = self.steps.pop()

    def _batch_step(self, entry: _BatchCall, outcome: CallOutcome) -> dict[str, object]:
        prepared = entry.prepared
        return dict(
            tool=entry.call.name,
            conditions=prepared.conditions if prepared is not None else entry.call.args,
            seconds=round(outcome.ended - outcome.started, 3),
            evidence_count=self.ledger.next_number - 1,
            numbers=[],
            research_count=self.ledger.research_used,
            **({"invalid": True} if outcome.status == "done" else {"failed": True}),
            **self._mode_record(entry.call.name),
        )

    def _complete_batch_call(
        self,
        entry: _BatchCall,
        entries: Sequence[_BatchCall],
        run: _SubagentRun | None,
    ) -> CallOutcome:
        self.search_summary = None
        if entry.outcome is not None:
            outcome = entry.outcome
            self.steps.append(entry.step if entry.step is not None else self._batch_step(entry, outcome))
            return outcome
        prepared = entry.prepared
        if prepared is None:
            raise RuntimeError("missing_prepared_call")
        if entry.duplicate is not None:
            now = self.budget.elapsed
            text = self._repeat(prepared, entries[entry.duplicate].numbers, same_response=True)
            return CallOutcome(text, None, "done", now, now)
        if run is None:
            now = self.budget.elapsed
            return CallOutcome(self._repeat(prepared, entry.numbers), None, "done", now, now)
        if run.result is None:
            outcome = CallOutcome(run.failure, None, "failed", run.started, run.ended)
            step = self._batch_step(entry, outcome)
            step.update(parallel=True, started_s=round(run.started, 3), ended_s=round(run.ended, 3))
            self.steps.append(step)
            return outcome
        first_number = self.ledger.next_number
        result = _renumber(run.result, self.ledger.absorb(run.ledger))
        entry.numbers = result.evidence
        text = self._finish(prepared, result, first_number, run.started, ended=run.ended)
        return CallOutcome(
            text, self.search_summary, "done", run.started, run.ended, tuple(sorted(run.ledger.mail_ids))
        )

    def execute_batch(self, calls: Sequence[ToolCall]) -> list[CallOutcome]:
        if not self.parallel or sum(call.name in SUBAGENT_TOOLS for call in calls) < 2:
            return [self._execute_outcome(call) for call in calls]
        self.check_cancel()
        entries = [_BatchCall(call) for call in calls]
        first_calls: dict[tuple[str, str], int] = {}
        futures: dict[int, Future[_SubagentRun]] = {}
        with ThreadPoolExecutor(max_workers=MAX_PARALLEL, thread_name_prefix="qa-sub") as pool:
            for i, entry in enumerate(entries):
                if entry.call.name not in SUBAGENT_TOOLS:
                    continue
                started = self.budget.elapsed
                prepared = self._prepare(entry.call)
                if isinstance(prepared, str):
                    entry.outcome = CallOutcome(prepared, None, "done", started, self.budget.elapsed)
                    continue
                entry.prepared = prepared
                if prepared.key is None:
                    raise RuntimeError("missing_subagent_key")
                first = first_calls.setdefault(prepared.key, i)
                if first != i:
                    entry.duplicate = first
                elif (previous := self._previous_calls.get(prepared.key)) is not None:
                    entry.numbers = tuple(previous)
                else:
                    context = copy_context()
                    context.run(batch_call_id.set, entry.call.id)
                    context.run(trace_span.set, f"t:{entry.call.id}")
                    futures[i] = pool.submit(context.run, self._run_subagent, prepared, self.ledger.child())
            for entry in entries:
                if entry.call.name not in SUBAGENT_TOOLS:
                    self._execute_batch_main(entry)
            wait(futures.values())
        # 결과를 하나라도 옮기기 전에 중지 예외를 확인한다.
        runs = {i: future.result() for i, future in futures.items()}
        self.check_cancel()
        return [self._complete_batch_call(entry, entries, runs.get(i)) for i, entry in enumerate(entries)]
