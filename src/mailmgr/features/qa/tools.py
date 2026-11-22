"""메인 에이전트의 읽기 전용 도구. 모델 인자와 결과 크기를 여기서 제한한다."""

import ast
import base64
import json
import re
import time
import unicodedata
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime
from typing import Any

from langchain_core.messages import HumanMessage

from mailmgr.core.llm.tools import ToolCall, ToolSpec
from mailmgr.core.markdown.excerpt import MAX_CHARS, MIN_CHARS, find_excerpt, source_line
from mailmgr.features.qa.domain.calc import CalcError, evaluate, uses_date
from mailmgr.features.qa.domain.ledger import Ledger
from mailmgr.features.qa.domain.limits import Budget
from mailmgr.features.qa.domain.text_grep import GrepError, GrepResult, grep_text, options_from_args
from mailmgr.features.qa.evidence import find_evidence
from mailmgr.features.qa.inquiry import unreplied
from mailmgr.features.qa.ports import (
    AttachmentMatches,
    CardItem,
    Deps,
    EvidenceResult,
    GrepTarget,
    MailQuery,
    MailRow,
    RelatedThread,
    ThreadStatus,
)
from mailmgr.features.qa.reader import DATA_BANNER, explore, row_header
from mailmgr.features.qa.settings import EvidenceMode
from mailmgr.features.qa.versions import version_text as _version

TOOL_RESULT_CHARS = 3000
SUMMARY_CHARS = 100  # 스레드 상태의 안내용 요약 길이
CARD_ROLES = {
    "request": "요청",
    "answer": "답",
    "decision": "결정",
    "report": "보고",
    "ack": "확인",
    "notice": "알림",
    "forward": "전달",
}
CARD_ITEM_LABELS = {"decision": "결정", "change": "변경", "result": "결과", "action": "요청"}
MAX_PARTICIPANTS = 10
# 메인 grep 한 번에 근거로 올리는 맞은 줄 수. 넓은 정규식이 장부를 불려 요약이 떨어졌다(j12v, 평균 29개).
GREP_LINES = 8
GREP_REST_MAILS = 10
GREP_REST_CHARS = 200
# 메인 grep(후보 12): 정규식은 사전 거르기가 없어 최신 메일부터 이 시간만 찾는다. 덩어리 글 표시 상한.
GREP_SECONDS = 3.0
GREP_BLOCK_CHARS = 600
GREP_QUERY_ROWS = 100
GREP_FLAGS = (
    "fixed_strings",
    "ignore_case",
    "word",
    "invert",
    "before",
    "after",
    "context",
    "max_count",
    "count",
    "only_matching",
    "files_with_matches",
)
SQL_ROWS = 50
IMAGE_STAGE = "qa_image"
MAX_IMAGE_QUESTIONS = 5  # 한 번에 묻는 내용 이미지 수
IMAGE_ANSWER_CHARS = 400  # 다섯 답이 도구 결과 한도 안에 들어가는 길이
NOT_IN_IMAGE = "이 이미지에 없음"
NO_NEW_CHUNKS = "새 조각 없음. 이미 받은 조각으로 답하거나, 정말 없으면 not_found로 내세요"


def _spec(name: str, description: str, properties: dict[str, Any], *required: str) -> ToolSpec:
    return ToolSpec(
        name,
        description,
        dict(type="object", properties=properties, required=list(required), additionalProperties=False),
    )


_DATE = {"type": "string", "format": "date"}
_STRING = {"type": "string", "minLength": 1, "maxLength": 2000}
_MAIL = {"type": "integer", "minimum": 1}
_QUERY: dict[str, Any] = {
    "date_from": _DATE,
    "date_to": _DATE,
    "sender": _STRING,
    "participant": _STRING,
    "folders": {"type": "array", "items": {"type": "string", "pattern": "^[1-9][0-9]*$"}, "default": []},
    "has_attachment": {"type": "boolean"},
    "state": {"type": "string", "enum": ["indexed", "record_only"]},
    "to_me": {"type": "string", "enum": ["to", "cc"]},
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
MAIN_TOOLS = (
    _spec(
        "semantic_search",
        "내용을 하이브리드 검색해 실제 근거 문장을 찾는다",
        {
            "query": _STRING,
            "variants": {"type": "array", "maxItems": 3, "items": _STRING, "default": []},
            "date_from": _DATE,
            "date_to": _DATE,
            "people": {"type": "array", "maxItems": 5, "items": _STRING, "default": []},
            "in_attachments": {"type": "boolean", "default": True},
        },
        "query",
    ),
    _spec(
        "explore",
        "메일·스레드·첨부 원문 또는 OKF에서 근거를 읽는다. "
        "mail_ids는 시작 메일 1~5통이며, 여러 메일을 읽어야 하면 한 번에 함께 넣는다",
        {"task": _STRING, "mail_ids": {"type": "array", "items": _MAIL, "minItems": 1, "maxItems": 5}},
        "task",
    ),
    _spec("count_mails", "조건에 맞는 메일 수를 센다", _QUERY),
    _spec(
        "list_mails",
        "메일 목록. 요약은 안내용이며 근거가 아니다",
        {
            **_QUERY,
            "order": {"type": "string", "enum": ["newest", "oldest"], "default": "newest"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20},
        },
    ),
    _spec(
        "thread_status",
        "스레드 개요(overview), 보낸 순서의 메일(mails), 카드 항목의 원문 근거(items)를 본다. "
        "요약은 안내용이다",
        {
            "mail_id": _MAIL,
            "view": {"type": "string", "enum": ["overview", "mails", "items"], "default": "overview"},
        },
        "mail_id",
    ),
    _spec(
        "grep",
        "grep처럼 대상 메일 전체의 본문·첨부 글·첨부 이름을 줄 단위로 찾는다. "
        "pattern은 정규식이며 맞은 줄은 근거 번호를 받는다. "
        "옵션: fixed_strings(-F) ignore_case(-i) word(-w) invert(-v) before·after·context(-B·-A·-C) "
        "max_count(-m) count(-c) only_matching(-o) files_with_matches(-l). -c·-o·-l 결과는 조회 근거 하나다. "
        "좁히기: date_from·date_to·sender·folders·mail_ids·in(body·attachments·all)",
        {
            "pattern": {"type": "string", "minLength": 1, "maxLength": 500},
            **{name: {"type": "boolean"} for name in ("fixed_strings", "ignore_case", "word", "invert")},
            **{
                name: {"type": "integer", "minimum": 0, "maximum": 10}
                for name in ("before", "after", "context")
            },
            "max_count": {"type": "integer", "minimum": 1, "maximum": 50},
            **{name: {"type": "boolean"} for name in ("count", "only_matching", "files_with_matches")},
            "date_from": _DATE,
            "date_to": _DATE,
            "sender": _STRING,
            "folders": _QUERY["folders"],
            "mail_ids": {"type": "array", "maxItems": 20, "items": _MAIL},
            "in": {"type": "string", "enum": ["body", "attachments", "all"]},
        },
        "pattern",
    ),
    _spec(
        "sql_search",
        "질문용 표를 읽기 전용 SELECT 하나로 조회해 세거나 묶어 세거나 나열한다. "
        "표: mails(mail_id, thread_id, date 현지 시각 'YYYY-MM-DD HH:MM:SS', sender_name, sender_address, "
        "subject, folder, has_attachment 0·1, state), recipients(mail_id, kind to·cc, name, address), "
        "attachments(mail_id, name, ext, size, "
        "is_inline 0·1). 본문은 없다. 결과 50행까지 보이며 결과 전체가 조회 근거 하나다",
        {"sql": {"type": "string", "minLength": 1, "maxLength": 2000}},
        "sql",
    ),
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
            "sources": {"type": "array", "maxItems": 10, "items": _MAIL},
        },
        "expression",
        "sources",
    ),
    _spec(
        "find_attachment",
        "파일 이름 일부로 그 파일(같은 내용 포함)이 첨부된 메일을 보낸 순서로 찾는다. "
        "같은 파일끼리 묶고 판을 함께 보인다",
        {
            "name": {"type": "string", "minLength": 1, "maxLength": 200},
            "order": {"type": "string", "enum": ["oldest", "newest"], "default": "oldest"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20},
        },
        "name",
    ),
    _spec(
        "ask_image",
        "그 메일의 내용 이미지마다 이미지 모델에 같은 질문을 한다. 질문은 메일 문맥 없이 이미지 내용만",
        {"mail_id": _MAIL, "question": {"type": "string", "minLength": 1, "maxLength": 300}},
        "mail_id",
        "question",
    ),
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
    {"numbers": {"type": "array", "minItems": 1, "maxItems": 8, "items": _MAIL}},
    "numbers",
)
DIRECT_SEARCH = replace(
    MAIN_TOOLS[0], description="검색 후보 원문을 돌려준다. 질문과 관련된 후보만 골라 그 번호로 인용한다"
)
DIRECT_TOOLS = (DIRECT_SEARCH, *MAIN_TOOLS[1:-1], RECALL, SUBMIT)


def _validate(value: Any, schema: dict[str, Any]) -> None:
    kind = schema["type"]
    expected: Any = {"string": str, "integer": int, "boolean": bool, "object": dict, "array": list}[kind]
    if type(value) is not expected:
        raise ValueError("invalid_argument")
    if "enum" in schema and value not in schema["enum"]:
        raise ValueError("invalid_argument")
    if kind == "string":
        if not schema.get("minLength", 0) <= len(value) <= schema.get("maxLength", 10000):
            raise ValueError("invalid_argument")
        if schema.get("format") == "date" and date.fromisoformat(value).isoformat() != value:
            raise ValueError("invalid_argument")
        if schema.get("pattern") and (not value.isascii() or not value.isdecimal() or int(value) < 1):
            raise ValueError("invalid_argument")
    if kind == "integer" and not schema.get("minimum", 0) <= value <= schema.get("maximum", 2**63 - 1):
        raise ValueError("invalid_argument")
    if kind == "array":
        if not schema.get("minItems", 0) <= len(value) <= schema.get("maxItems", 100):
            raise ValueError("invalid_argument")
        for item in value:
            _validate(item, schema["items"])
    if kind == "object":
        properties = schema["properties"]
        if set(value) - set(properties) or any(key not in value for key in schema["required"]):
            raise ValueError("invalid_argument")
        for key, item in value.items():
            _validate(item, properties[key])


def validate_call(call: ToolCall, specs: Iterable[ToolSpec] = MAIN_TOOLS) -> ToolSpec:
    spec = next((s for s in specs if s.name == call.name), None)
    if spec is None:
        raise ValueError("invalid_tool")
    _validate(call.args, spec.parameters)
    if call.args.get("date_from", "") > call.args.get("date_to", "9999-12-31"):
        raise ValueError("invalid_date_range")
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


def _grep_excerpt(text: str, lo: int, hi: int, pattern: Any) -> str:
    """맞은 줄 하나를 근거 문장 길이(8~300자)에 맞춘 원문 구간."""
    if hi - lo > MAX_CHARS:
        match = pattern.search(text, lo, hi)
        center = match.start() if match else lo
        lo = max(lo, min(center - MAX_CHARS // 2, hi - MAX_CHARS))
        hi = lo + MAX_CHARS
    while len("".join(text[lo:hi].split())) < MIN_CHARS and hi < len(text):
        nxt = text.find("\n", hi + 1)
        hi = len(text) if nxt < 0 else nxt
        if hi - lo > MAX_CHARS:
            hi = lo + MAX_CHARS
            break
    return text[lo:hi].strip()


def bounded(text: str) -> str:
    prefix = DATA_BANNER + "\n"
    return prefix + text[: TOOL_RESULT_CHARS - len(prefix)]


def _day(value: str | None) -> str:
    """UTC ISO 시각을 PC 현지 날짜로. 읽을 수 없으면 앞 10자."""
    if not value:
        return "?"
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone().date().isoformat()
    except ValueError:
        return value[:10]


def _period(first: str | None, last: str | None) -> str:
    start, end = _day(first), _day(last)
    return start if start == end else f"{start}~{end}"


def _summary(text: str | None) -> str:
    return " ".join((text or "").split())[:SUMMARY_CHARS]


def _thread_heading(thread: RelatedThread, number: int) -> str:
    return (
        f"- {thread.subject[:200]} | 기간 {_period(thread.first_date, thread.last.date)}"
        f" | {thread.count}통 | 마지막 [{number}]"
    )


def _mail_guidance(status: ThreadStatus) -> dict[int, str]:
    guidance = {
        member.row.mail_id: f" 요약(안내용): {summary}"
        for member in status.members
        if (summary := _summary(member.row.summary))
    }
    if status.card is not None:
        for mail_id, line, role in status.card.lines:
            if brief := _summary(line):
                role_label = f" · {CARD_ROLES[role]}" if role in CARD_ROLES else ""
                guidance[mail_id] = f"{role_label} · 한 줄(안내용): {brief}"
    return guidance


def _thread_mail_heading(row: MailRow, number: int, *, last: bool) -> str:
    return ("마지막 " if last else "") + f"[{number}] " + json.dumps(row_header(row), ensure_ascii=False)


@dataclass(frozen=True)
class _VerifiedCardItem:
    row: MailRow
    body: str
    quote: str
    display: str
    kind: str


class Executor:
    def __init__(
        self,
        deps: Deps,
        ledger: Ledger,
        budget: Budget,
        check_cancel: Callable[[], None],
        *,
        evidence_mode: EvidenceMode = "grader",
    ) -> None:
        self.deps, self.ledger, self.budget, self.check_cancel = deps, ledger, budget, check_cancel
        self.evidence_mode = evidence_mode
        self.notices: list[str] = []
        self.steps: list[dict[str, object]] = []
        self.specs = DIRECT_TOOLS if evidence_mode == "direct" else MAIN_TOOLS
        self.search_summary: str | None = None
        # 메인 그래프가 턴마다 새 실행기를 만든다.
        self._previous_calls: dict[tuple[str, str], Sequence[int]] = {}
        # 마지막 하위 질문 목록 (항목 글, 다 찾았는가). 답 점검이 참고한다.
        self.plan: tuple[tuple[str, bool], ...] = ()

    def _fits(self, text: str) -> bool:
        return len(DATA_BANNER) + 1 + len(text) <= TOOL_RESULT_CHARS

    def _card_items(self, status: ThreadStatus) -> list[_VerifiedCardItem]:
        if status.card is None:
            return []
        by_mail: dict[int, list[CardItem]] = {}
        for item in status.card.items:
            by_mail.setdefault(item.mail_id, []).append(item)
        verified = []
        for member in status.members:  # 오래된 메일의 항목부터 덜어낼 수 있게 모은다.
            items = by_mail.get(member.row.mail_id)
            if not items:
                continue
            self.check_cancel()
            mail = self.deps.read.mail_text(member.row.mail_id)
            if mail is None:
                continue
            body = mail.body if mail.new_body is None else mail.new_body
            for item in items:
                label = CARD_ITEM_LABELS.get(item.kind)
                quote = item.quote if find_excerpt(body, item.quote) else source_line(body, item.quote)
                if not label or quote is None:
                    continue
                details = [f"담당 {_summary(item.owner)}"] if item.owner else []
                if item.due:
                    details.append(f"기한 {_summary(item.due)}")
                guidance = f" ({', '.join([*details, '안내용'])})" if details else ""
                display = f'{label}(안내용): {" ".join(item.text.split())[:120]} — 원문: "{quote}"{guidance}'
                verified.append(_VerifiedCardItem(mail.row, body, quote, display, item.kind))
        return verified

    def _thread_status(self, mail_id: int, view: str) -> str:
        conditions = {"mail_id": mail_id, "view": view}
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
        title = (
            f"스레드 [{q}]: {rows[0].subject[:300]} | 참여: {shown_people or '없음'}"
            f" | 기간 {_period(rows[0].date, rows[-1].date)} | {len(rows)}통"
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
            counts = Counter(item.kind for item in self._card_items(status))
            count_line = " · ".join(f"{label} {counts[kind]}" for kind, label in CARD_ITEM_LABELS.items())
            item_counts = f"항목: {count_line} — 근거 문장은 view=items"
        guidance = _mail_guidance(status).get(last.mail_id, "")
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
        guidance = _mail_guidance(status)

        def render(keep: list[int], *, summaries: bool) -> str:
            lines = [title]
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
        items = self._card_items(status)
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

    def _grep_all(self, args: dict[str, Any]) -> tuple[str, dict[str, object]]:
        """메인 grep(후보 12). 맞은 줄은 줄마다 근거, -c·-o·-l은 조회 근거 하나."""
        flags: dict[str, object] = {k: args[k] for k in GREP_FLAGS if k in args}
        filters: dict[str, object] = {
            k: args[k] for k in ("date_from", "date_to", "sender", "folders", "mail_ids", "in") if k in args
        }
        conditions: dict[str, object] = dict(pattern=args["pattern"], **flags, **filters)
        try:
            options = options_from_args(args)
            options.compile()
        except GrepError as error:
            return bounded(str(error)), {**conditions, "matches": 0}
        self.ledger.record_search(dict(tool="grep", **conditions))
        query = MailQuery(
            date_from=args.get("date_from"),
            date_to=args.get("date_to"),
            sender=args.get("sender"),
            folders=tuple(args.get("folders", ())),
        )
        deadline = time.monotonic() + GREP_SECONDS
        seen: set[int] = set()
        stopped: int | None = None
        found: list[tuple[GrepTarget, GrepResult]] = []
        for target in self.deps.read.grep_targets(query, args.get("mail_ids"), args.get("in", "all")):
            self.check_cancel()
            if time.monotonic() > deadline:
                stopped = len(seen)
                break
            seen.add(target.row.mail_id)
            try:
                result = grep_text(target.text, options)
            except GrepError as error:
                return bounded(str(error)), {**conditions, "matches": 0}
            if result.total:
                found.append((target, result))
        total = sum(r.total for _, r in found)
        conditions["matches"] = total
        note = f"\n최신 {stopped}통까지만 찾았다. 날짜·보낸 사람으로 좁혀라" if stopped is not None else ""
        if not total:
            return bounded(f"'{options.pattern}'에 맞는 줄 없음{note}"), conditions
        if options.count or options.only_matching or args.get("files_with_matches") is True:
            return self._grep_query(options.pattern, conditions, found, args) + note, conditions
        return self._grep_lines(found, total, options, note), conditions

    def _grep_query(
        self,
        pattern: str,
        conditions: dict[str, object],
        found: list[tuple[GrepTarget, GrepResult]],
        args: dict[str, Any],
    ) -> str:
        rows: dict[int, MailRow] = {}
        per_mail: Counter[int] = Counter()
        matches: list[dict[str, object]] = []
        for target, result in found:
            rows.setdefault(target.row.mail_id, target.row)
            per_mail[target.row.mail_id] += result.total
            matches.extend(dict(mail_id=target.row.mail_id, text=value) for _, value in result.only)
        results: list[dict[str, object]]
        if args.get("only_matching") is True and not args.get("count"):
            results = matches[:GREP_QUERY_ROWS]
            label, count = f"글자 찾기 '{pattern}' 맞은 글 {len(matches)}개", len(matches)
            lines = [f"메일 {m['mail_id']}: {m['text']}" for m in results]
        else:
            results = [{"mail_id": mid, "lines": n} for mid, n in list(per_mail.items())[:GREP_QUERY_ROWS]]
            if args.get("count") is True:
                label, count = (
                    f"글자 찾기 '{pattern}' 맞은 줄 {sum(per_mail.values())}개, 메일 {len(per_mail)}통",
                    sum(per_mail.values()),
                )
            else:
                label, count = f"글자 찾기 '{pattern}' 맞은 메일 {len(per_mail)}통", len(per_mail)
            lines = [
                f"메일 {mid} {(rows[mid].date or '')[:10]} {rows[mid].sender_name or ''} "
                f"{rows[mid].subject[:80]} ({n}줄)"
                for mid, n in per_mail.items()
            ]
        n = self.ledger.add_query(
            "grep", {**conditions, "results": results}, count, mail_ids=list(rows)[:50], label=label
        )
        shown: list[str] = [f"조회 조건 [{n}]: {label}"]
        for index, line in enumerate(lines):
            if not self._fits("\n".join([*shown, line, "외 0000건"])):
                shown.append(f"외 {len(lines) - index}건")
                break
            shown.append(line)
        return bounded("\n".join(shown))

    def _grep_lines(
        self, found: list[tuple[GrepTarget, GrepResult]], total: int, options: Any, note: str
    ) -> str:
        """맞은 줄은 보인 줄만 근거로, 한 번에 GREP_LINES줄까지. 나머지 메일은 근거 없이 목록만."""
        pattern = options.compile()
        entries: list[str] = []
        cited = 0
        shown: set[int] = set()
        reserve = "x" * GREP_REST_CHARS
        full = False
        for target, result in found:
            for block in result.blocks:
                spans: list[tuple[int, int]] = []
                offset = block.lo
                for line_no, piece in enumerate(target.text[block.lo : block.hi].split("\n"), block.line):
                    lo, hi = offset, offset + len(piece)
                    offset = hi + 1
                    if line_no in block.matched_lines and cited + len(spans) < GREP_LINES:
                        spans.append((lo, hi))
                if not spans:
                    full = cited >= GREP_LINES
                    break
                file = f" 파일: {target.file_name[:200]}" if target.file_name else ""
                body = target.text[block.lo : block.hi]
                if len(body) > GREP_BLOCK_CHARS:
                    body = body[:GREP_BLOCK_CHARS] + "…"
                header = json.dumps(row_header(target.row), ensure_ascii=False)
                head = f"{header}{file} 줄 {block.line}\n{body}"
                guess = ",".join("0000" for _ in spans)
                if not self._fits("\n".join([*entries, f"[{guess}] {head}", f"외 0000건{note}", reserve])):
                    full = True
                    break
                numbers: list[int] = []
                for lo, hi in spans:
                    n = self.ledger.add_passage(
                        target.row.mail_id,
                        target.text,
                        _grep_excerpt(target.text, lo, hi, pattern),
                        header=row_header(target.row),
                        owner_kind=target.owner_kind,
                        part=target.part,
                        attachment_id=target.attachment_id,
                        blob_hash=target.blob_hash,
                    )
                    if n is not None:
                        numbers.append(n)
                if not numbers:
                    continue
                entries.append(f"[{','.join(str(n) for n in numbers)}] {head}")
                cited += len(numbers)
                shown.add(target.row.mail_id)
            if full:
                break
        if not entries:
            return bounded(
                f"'{options.pattern}'에 맞는 줄을 근거로 등록하지 못했다(줄이 너무 짧거나 길다){note}"
            )
        if total > cited:
            entries.append(f"외 {total - cited}건")
        rest: dict[int, int] = {}
        for target, result in found:
            if target.row.mail_id not in shown:
                rest[target.row.mail_id] = rest.get(target.row.mail_id, 0) + result.total
        if rest:
            listed = ", ".join(f"{mid}({n}줄)" for mid, n in list(rest.items())[:GREP_REST_MAILS])
            more = f" 외 {len(rest) - GREP_REST_MAILS}통" if len(rest) > GREP_REST_MAILS else ""
            entries.append(
                f"그 밖에 맞은 메일(근거 아님, mail_ids로 좁히거나 explore로 읽는다): 메일 {listed}{more}"
            )
        return bounded("\n".join(entries) + note)

    def _sql_search(self, sql: str) -> tuple[str, dict[str, object]]:
        self.ledger.record_search(dict(tool="sql_search", sql=sql))
        result = self.deps.read.sql_search(sql, limit=SQL_ROWS)
        if result.error is not None:
            return bounded(result.error), dict(sql=sql, rows=0)
        columns = list(result.columns)
        rows = [list(r) for r in result.rows]
        mail_ids: list[int] = []
        if "mail_id" in columns:
            index = columns.index("mail_id")
            for row in rows:
                value = row[index]
                if isinstance(value, int) and value not in mail_ids:
                    mail_ids.append(value)
        label = f"질의 결과 {result.total}행"
        n = self.ledger.add_query(
            "sql_search",
            dict(sql=sql, columns=columns, rows=rows),
            result.total,
            mail_ids=mail_ids,
            label=label,
        )
        lines = [f"조회 조건 [{n}]: {label}", " | ".join(columns)]
        for index, row in enumerate(rows):
            line = " | ".join("" if v is None else str(v) for v in row)
            if not self._fits("\n".join([*lines, line, "외 0000행"])):
                lines.append(f"외 {result.total - index}행")
                break
            lines.append(line)
        else:
            if result.total > len(rows):
                lines.append(f"외 {result.total - len(rows)}행")
        return bounded("\n".join(lines)), dict(sql=sql, rows=result.total)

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

    def _chunk_title(self, number: int) -> str:
        subject = self.ledger.get(number).header.get("subject") or "(제목 없음)"
        return " ".join(str(subject).split())

    def _evidence_lines(self, numbers: Iterable[int], *, chunks_before: int = 0) -> list[str]:
        lines = []
        for n in numbers:
            e = self.ledger.get(n)
            if e.kind == "chunk" and n < chunks_before:
                lines.append(f"[{n}] 앞에서 본 조각: {self._chunk_title(n)}")
                continue
            if e.kind == "query":
                lines.append(f"조회 조건 [{n}]: {e.label}")
                files = e.conditions.get("files", [])
                for file in files if isinstance(files, list) else []:
                    lines.append(
                        f"첨부: {file['name']} 판 {file['ordinal']}/{file['total']}"
                        + (" 최신판" if file["is_latest"] else "")
                        + f" 처음 메일 {file['first_mail_id']}"
                    )
                continue
            lines.append(f"[{n}] {json.dumps(e.header, ensure_ascii=False)}\n{e.text}")
        return lines

    def _evidence(self, result: EvidenceResult, *, first_new_chunk: int | None = None) -> str:
        self.notices.extend(result.notices)
        lines = self._evidence_lines(result.evidence, chunks_before=first_new_chunk or 0)
        for n in result.images:
            image = self.ledger.image(n)
            lines.append(f"이미지 {n}: 메일 {image.mail_id} {image.description}")
        if not lines:
            lines.append("근거 없음. 찾아본 조건: " + json.dumps(self.ledger.searched, ensure_ascii=False))
        lines.append(f"다시 검색 사용: {self.ledger.research_used}")
        if first_new_chunk is not None:
            if not any(n >= first_new_chunk and self.ledger.get(n).kind == "chunk" for n in result.evidence):
                lines.append(NO_NEW_CHUNKS)
            return DATA_BANNER + "\n" + "\n".join(lines)
        text = "\n".join(lines)
        return bounded(text)

    def _search_summary(self, numbers: tuple[int, ...], first_number: int) -> str | None:
        chunks = [n for n in numbers if self.ledger.get(n).kind == "chunk"]
        if not any(n >= first_number for n in chunks):
            return None
        titles = dict.fromkeys(self._chunk_title(n) for n in chunks)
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
                lines.extend(
                    json.dumps(row_header(row), ensure_ascii=False)
                    for row in self.deps.read.rows(entry.mail_ids)
                )
            elif entry.kind == "calculation":
                lines.append(f"[{n}] 계산: {entry.conditions['expression']} = {entry.conditions['result']}")
            else:
                lines.extend(self._evidence_lines((n,)))
        return DATA_BANNER + "\n" + "\n".join(lines)

    def _rows(
        self,
        rows: list[MailRow],
        query_number: int,
        files: list[tuple[str, ...]] | None = None,
        *,
        similar: bool = False,
    ) -> str:
        headers = []
        summaries = []
        for i, row in enumerate(rows):
            n = self.ledger.add_meta(row.mail_id, row_header(row))
            attached = f" 첨부: {', '.join(files[i][:5])}" if files and files[i] else ""
            if similar:
                # 이름 벡터로 찾은 줄은 모델이 맞는 파일인지 판단하게 표시한다.
                attached += " (비슷한 이름)"
            headers.append(f"[{n}] " + json.dumps(row_header(row), ensure_ascii=False) + attached)
            summaries.append((row.summary or "")[:300])
        prefix = f"조회 조건 [{query_number}], {len(rows)}통\n"
        lines = [h + (f" 요약(안내용): {s}" if s else "") for h, s in zip(headers, summaries, strict=True)]
        if len(DATA_BANNER) + 1 + len(prefix + "\n".join(lines)) > TOOL_RESULT_CHARS:
            lines = headers
        while lines:
            remainder = f"\n외 {len(rows) - len(lines)}통" if len(lines) < len(rows) else ""
            text = prefix + "\n".join(lines) + remainder
            if len(DATA_BANNER) + 1 + len(text) <= TOOL_RESULT_CHARS:
                return bounded(text)
            lines.pop()
        return bounded(prefix + f"외 {len(rows)}통")

    def _attachment_rows(self, attached: AttachmentMatches, query_number: int) -> str:
        """파일 순서는 지키고 다른 판 → 재첨부 번호 → 뒤쪽 파일 순으로 줄인다."""
        numbers: dict[tuple[int, str | None], int] = {}

        def number(row: MailRow) -> int:
            # 최초 실림은 발신일, 기존 목록은 수신일을 쓰므로 같은 메일도 날짜가 다를 수 있다.
            key = (row.mail_id, row.date)
            if key not in numbers:
                numbers[key] = self.ledger.add_meta(row.mail_id, row_header(row))
            return numbers[key]

        def first(row: MailRow) -> str:
            sender = row.sender_name or row.sender_address or "?"
            return f"[{number(row)}] (메일 {row.mail_id}·{_day(row.date)}·{sender})"

        headers: list[str] = []
        repeats: list[list[str]] = []
        others: list[list[str]] = []
        omitted = 0
        for file in attached.files:
            similar = " (비슷한 이름)" if attached.match == "similar" else ""
            headers.append(f"첨부: {file.name}{_version(file.version)}{similar} 처음 {first(file.first)}")
            repeats.append([f"[{number(r)}]" for r in file.mails if r.mail_id != file.first.mail_id])
            others.append([f"다른 판: {v.name}{_version(v)} 처음 {first(v.first)}" for v in file.others[:5]])
            omitted += max(0, len(file.others) - 5)

        def render() -> str:
            blocks = []
            for head, again, versions in zip(headers, repeats, others, strict=True):
                blocks.append(head + (" 다시 실림 " + ", ".join(again) if again else ""))
                blocks.extend(versions)
            remainder = f"\n외 {omitted}개" if omitted else ""
            return f"조회 조건 [{query_number}], {len(attached.mails)}통\n" + "\n".join(blocks) + remainder

        for optional in (others, repeats):
            for lines in reversed(optional):
                while lines and not self._fits(render()):
                    lines.pop()
                    omitted += 1
        while headers and not self._fits(render()):
            headers.pop()
            repeats.pop()
            others.pop()
            omitted += 1
        return bounded(render())

    def _ask_image(self, mail_id: int, question: str) -> str:
        """내용 이미지마다 한 번 묻는다. 한 이미지의 실패는 그 이미지만 '확인하지 못함'으로 둔다."""
        self.ledger.record_search(dict(tool="ask_image", mail_id=mail_id, question=question))
        images = self.deps.read.content_images(mail_id)[:MAX_IMAGE_QUESTIONS]
        if not images:
            return bounded("내용 이미지 없음")
        header: dict[str, object] | None = None
        lines: list[str] = []
        for ref in images:
            self.check_cancel()
            name = (ref.name or "본문 이미지")[:100]
            try:
                png = self.deps.read.image_png(mail_id, ref.blob_hash)
                if png is None:
                    raise ValueError("image_unavailable")
                url = "data:image/png;base64," + base64.b64encode(png).decode("ascii")
                content: list[str | dict[str, Any]] = [
                    {"type": "text", "text": question},
                    {"type": "image_url", "image_url": {"url": url}},
                ]
                result = self.deps.llm.call(
                    IMAGE_STAGE, [HumanMessage(content=content)], time_left=self.budget.time_left()
                )
                if result.status != "done":
                    raise ValueError("image_failed")
                answer = " ".join(result.text.split())[:IMAGE_ANSWER_CHARS]
            except InterruptedError:
                raise
            except Exception:  # 모델·변환 실패는 이 이미지에만 남긴다.
                lines.append(f"{name}: 확인하지 못함")
                continue
            self.check_cancel()
            if not answer or answer.lstrip("'\"‘“").startswith(NOT_IN_IMAGE):
                lines.append(f"{name}: {NOT_IN_IMAGE}")
                continue
            if header is None:
                rows = self.deps.read.rows([mail_id])
                header = row_header(rows[0]) if rows else {"mail_id": mail_id}
            n = self.ledger.add_image_answer(
                mail_id,
                ref.blob_hash,
                answer,
                question=question,
                header=header,
                attachment_id=ref.attachment_id,
            )
            if n is None:
                lines.append(f"{name}: {NOT_IN_IMAGE}")
                continue
            image = self.ledger.add_image(mail_id, ref.blob_hash, (ref.description or name)[:300])
            lines.append(f"[{n}] {name}: {answer} (이미지 {image})")
        return bounded("\n".join(lines))

    def execute(self, call: ToolCall, *, forced: bool = False) -> str:
        self.check_cancel()
        self.search_summary = None
        started = self.budget.elapsed
        try:
            spec = validate_call(call, self.specs)
        except (ValueError, TypeError, OverflowError):
            return bounded("도구 인자가 올바르지 않습니다")
        args = call.args
        direct_search = call.name == "semantic_search" and self.evidence_mode == "direct"
        mode_record = {"mode": self.evidence_mode} if call.name == "semantic_search" else {}
        extra_record: dict[str, object] = {}
        conditions: dict[str, object] = dict(args)
        key = None
        if call.name not in {"plan", "submit_answer"}:
            defaults = {
                name: prop["default"]
                for name, prop in spec.parameters["properties"].items()
                if "default" in prop
            }
            normalized = _normalize_condition(defaults | args)
            key = (call.name, json.dumps(normalized, ensure_ascii=False, sort_keys=True))
            previous = self._previous_calls.get(key)
            if previous is not None:
                self.steps.append(
                    dict(
                        tool=call.name,
                        conditions=normalized,
                        repeated=True,
                        seconds=0,
                        **mode_record,
                        **({"numbers": []} if direct_search else {}),
                    )
                )
                text = _repeat_result(previous)
                return f"{text}\n{NO_NEW_CHUNKS}" if direct_search else text
        first_number = len(self.ledger.numbers) + 1
        search_numbers: tuple[int, ...] | None = None
        shared: dict[str, Any] = dict(
            deps=self.deps, ledger=self.ledger, budget=self.budget, check_cancel=self.check_cancel
        )
        if call.name == "semantic_search":
            searched = find_evidence(**args, **shared, evidence_mode=self.evidence_mode)
            text = self._evidence(searched, first_new_chunk=first_number if direct_search else None)
            if direct_search:
                search_numbers = searched.evidence
                self.search_summary = self._search_summary(search_numbers, first_number)
        elif call.name == "recall":
            text = self._recall(args["numbers"])
        elif call.name == "explore":
            explored = explore(**args, **shared)
            if explored.trace is not None:
                extra_record["reader"] = dict(explored.trace)
            text = self._evidence(explored)
        elif call.name == "list_unreplied":
            result = unreplied(**args, **shared)
            self.notices.extend(result.notices)
            text = (
                self._rows(list(result.rows), result.evidence[0])
                if result.evidence
                else bounded("내 주소가 없습니다")
            )
        elif call.name == "find_attachment":
            order = args.get("order", "oldest")
            attached = self.deps.read.mails_with_attachment(
                args["name"], newest_first=order == "newest", limit=args.get("limit", 20)
            )
            found = list(attached.mails)
            matched = list(dict.fromkeys(name for _, names in found for name in names))[:20]
            conditions = dict(
                name=args["name"],
                order=order,
                match=attached.match,
                matched_files=matched,
                files=[
                    dict(
                        blob_hash=f.blob_hash,
                        name=f.name,
                        ordinal=f.version.ordinal if f.version else None,
                        total=f.version.total if f.version else None,
                        is_latest=f.version.is_latest if f.version else None,
                        first_mail_id=f.first.mail_id,
                        mail_count=len(f.mails),
                    )
                    for f in attached.files[:20]
                ],
            )
            self.ledger.record_search(dict(tool=call.name, **conditions))
            n = self.ledger.add_query(
                call.name,
                conditions,
                len(found),
                mail_ids=[row.mail_id for row, _ in found],
                label="첨부 파일로 찾은 메일",
            )
            text = self._attachment_rows(attached, n)
        elif call.name == "ask_image":
            text = self._ask_image(args["mail_id"], args["question"])
        elif call.name == "thread_status":
            view = args.get("view", "overview")
            conditions = {"mail_id": args["mail_id"], "view": view}
            text = self._thread_status(args["mail_id"], view)
        elif call.name == "grep":
            text, conditions = self._grep_all(args)
        elif call.name == "sql_search":
            text, conditions = self._sql_search(args["sql"])
        elif call.name == "plan":
            self.plan = tuple((" ".join(i["text"].split()), i["done"]) for i in args["items"])
            lines = [f"{n}. {'☑' if done else '☐'} {item}" for n, (item, done) in enumerate(self.plan, 1)]
            text = bounded("하위 질문 목록(작업 메모, 인용하지 않음)\n" + "\n".join(lines))
        elif call.name == "calculate":
            text = self._calculate(args["expression"], args["sources"])
        elif call.name in {"count_mails", "list_mails"}:
            query = MailQuery(
                date_from=args.get("date_from"),
                date_to=args.get("date_to"),
                sender=args.get("sender"),
                participant=args.get("participant"),
                folders=tuple(args.get("folders", ())),
                has_attachment=args.get("has_attachment"),
                state=args.get("state"),
                to_me=args.get("to_me"),
            )
            query_conditions = asdict(query)
            self.ledger.record_search(dict(tool=call.name, **query_conditions))
            if call.name == "count_mails":
                count = self.deps.read.count_mails(query)
                n = self.ledger.add_query(
                    call.name,
                    query_conditions,
                    count,
                    mailbox_filter=self.deps.read.mailbox_filter(query),
                    label="메일 수",
                )
                text = bounded(f"조회 조건 [{n}]: {count}통")
            else:
                rows = self.deps.read.list_mails(
                    query,
                    newest_first=args.get("order", "newest") == "newest",
                    limit=args.get("limit", 20),
                )
                n = self.ledger.add_query(
                    call.name,
                    query_conditions,
                    len(rows),
                    mail_ids=[r.mail_id for r in rows],
                    mailbox_filter=self.deps.read.mailbox_filter(query),
                    label="메일 목록",
                )
                text = self._rows(rows, n)
        else:
            text = bounded("submit_answer는 단독으로 호출하세요")
        self.check_cancel()
        evidence_count = len(self.ledger.numbers)
        if key is not None:
            self._previous_calls[key] = (
                search_numbers if search_numbers is not None else range(first_number, evidence_count + 1)
            )
        self.steps.append(
            dict(
                tool=call.name,
                conditions=conditions,
                seconds=round(self.budget.elapsed - started, 3),
                evidence_count=evidence_count,
                # 이 호출이 새로 등록한 근거 번호 범위(진단용, 답에 쓰지 않음). 없으면 빈 목록.
                numbers=[first_number, evidence_count] if first_number <= evidence_count else [],
                research_count=self.ledger.research_used,
                **mode_record,
                **extra_record,
                **({"forced": True} if forced else {}),
            )
        )
        return text
