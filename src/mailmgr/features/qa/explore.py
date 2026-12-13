"""읽기 전용 작은 ReAct. 벤치마크는 원문 포함 동작 이력을 요청할 수 있다."""

import base64
import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, TypedDict

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from langgraph.graph import END, START, StateGraph

from mailmgr.core.llm.gateway import LlmResult
from mailmgr.core.llm.tools import ToolCall, ToolSpec, history_message, json_instruction
from mailmgr.features.qa.agents import EXPLORE
from mailmgr.features.qa.compact import message_chars
from mailmgr.features.qa.domain.ledger import Ledger
from mailmgr.features.qa.domain.limits import Budget
from mailmgr.features.qa.domain.refs import mail_ref, parse_ref
from mailmgr.features.qa.domain.vshell import COMMAND_CHARS, Output
from mailmgr.features.qa.events import activity_step, activity_text
from mailmgr.features.qa.ports import (
    DEFAULT_RATIO,
    AttachmentMatches,
    Candidate,
    Deps,
    EvidenceResult,
    MailRow,
)
from mailmgr.features.qa.report import ReportQuotes, localize_dates, report_feedback, source_prefix
from mailmgr.features.qa.report import row_header as row_header
from mailmgr.features.qa.shell_run import (
    DATA_BANNER as DATA_BANNER,
)
from mailmgr.features.qa.shell_run import (
    PAGE_CHARS,
    SH,
    ShellPage,
    ShellRunner,
    SourceBlock,
)
from mailmgr.features.qa.shell_run import (
    TOOL_RESULT_CHARS as TOOL_RESULT_CHARS,
)
from mailmgr.features.qa.thread_view import day
from mailmgr.features.qa.versions import file_header, register_version, version_text

_SOURCE_LINE = re.compile(r"^\[원천 \d+\] \([^)]+\) .+?:\d+: ", re.MULTILINE)
# 모델 호출 상한(P3 개선 3차 T1에서 6 → 10 → 20: 시작 메일을 여러 통 받는다). 그 뒤 report만 받는 호출 1회.
EXPLORE_STEPS = 20
REPORT_ONLY = (
    "읽기 단계를 다 썼습니다. report에 결과 요약과 아직 등록하지 않은 인용을 내세요. "
    "남은 인용이 없으면 quotes를 비우세요. 다른 도구는 쓸 수 없습니다."
)
INTERIM_REPORT = (
    "중간 보고다. 오래된 결과를 접기 전에 답에 필요한 인용을 report로 남겨라. "
    "탐색은 이어진다. 남길 것이 없으면 quotes를 비운다."
)
_QUOTE_CALL_LIMIT = 24
# report의 note(요청에 대한 결과 요약) 길이. 2026-11-29 사용자 결정으로 300 → 500.
NOTE_CHARS = 500
_QUOTES_PER_SOURCE = 5


def register_images(
    deps: Deps, ledger: Ledger, mail_ids: Sequence[int], check_cancel: Callable[[], None]
) -> tuple[int, ...]:
    numbers: list[int] = []
    for mid in dict.fromkeys(mail_ids):
        check_cancel()
        mail = deps.read.mail_text(mid)
        if mail is not None:
            images = [f for f in mail.files if f.kind == "image"][:3]
            numbers.extend(
                ledger.add_image(mid, f.blob_hash, (f.description or "내용 이미지")[:300]) for f in images
            )
    return tuple(numbers)


def _spec(name: str, description: str, properties: dict[str, Any], required: list[str]) -> ToolSpec:
    return ToolSpec(
        name,
        description,
        dict(type="object", properties=properties, required=required, additionalProperties=False),
    )


_QUOTES = {
    "type": "array",
    "maxItems": _QUOTE_CALL_LIMIT,
    "items": {
        "type": "object",
        "properties": {
            "source": {"type": "integer", "description": "인용한 글이 나온 [원천 N]의 번호 N"},
            "quote": {
                "type": "string",
                "description": "그 원천 원문을 그대로 옮긴 글(공백 빼고 8~300자). "
                "떨어진 구절은 원문 순서대로 …로 잇는다",
            },
        },
        "required": ["source", "quote"],
    },
    "description": f"답에 쓸 근거 인용 목록(한 번에 {_QUOTE_CALL_LIMIT}개, "
    f"원천당 {_QUOTES_PER_SOURCE}개까지). 근거가 없으면 빈 목록",
}
REPORT = _spec(
    "report",
    "읽은 원문의 근거 인용과 요청에 대한 결과 요약을 보고한다",
    {
        "quotes": _QUOTES,
        "note": {
            "type": "string",
            "description": f"요청에 대한 탐색 결과 요약({NOTE_CHARS}자까지). "
            "인용한 내용이 요청의 무엇에 답하는지 그 근거를 적고, 찾지 못하거나 확인하지 못한 점도 적는다. "
            "이 글은 출처가 되지 않으니 답이 될 사실은 quotes로 낸다",
        },
    },
    ["quotes", "note"],
)
_IMAGE_QUESTION_CHARS = 300
_IMAGE_COUNT = 5
_IMAGE_ANSWER_CHARS = 400
IMAGE_NEEDS_MAIL = (
    "ask_image에는 메일 번호(mail:번호)를 넣으세요. thread:번호면 thread_status로 메일을 고르세요"
)
_NOT_IN_IMAGE = "이 이미지에 없음"
_IMAGE_LINE = re.compile(r"이미지[ \t]+([1-5])[ \t]*[:：][ \t]*(\S.*)")
ASK_IMAGE = _spec(
    "ask_image",
    "그 메일의 내용 이미지마다 이미지 모델에 같은 질문을 한다. 질문은 메일 문맥 없이 이미지 내용만",
    {
        "mail_id": {"type": "string", "minLength": 1, "maxLength": 24, "description": "mail:번호"},
        "question": {"type": "string", "minLength": 1, "maxLength": _IMAGE_QUESTION_CHARS},
    },
    ["mail_id", "question"],
)
_FIND_ATTACHMENT_LIMIT = 3
FIND_ATTACHMENT = _spec(
    "find_attachment",
    "파일 이름 일부로 그 파일(같은 내용 포함)이 첨부된 메일을 보낸 순서로 찾는다. "
    "같은 파일끼리 묶고 판을 함께 보인다",
    {
        "name": {"type": "string", "minLength": 1, "maxLength": 200},
        "order": {"type": "string", "enum": ["oldest", "newest"], "default": "oldest"},
        "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20},
    },
    ["name"],
)
EXPLORE_DEFINITIONS: dict[str, ToolSpec] = {
    spec.name: spec for spec in (SH, ASK_IMAGE, FIND_ATTACHMENT, REPORT)
}


def explore_specs(off: frozenset[str] = frozenset()) -> tuple[ToolSpec, ...]:
    """읽기·탐색이 쓰는 도구. agents.EXPLORE 순서에서 꺼진 도구를 뺀다(필수 report는 남는다)."""
    off = off - EXPLORE.required
    return tuple(EXPLORE_DEFINITIONS[name] for name in EXPLORE.names if name not in off)


@dataclass(frozen=True)
class AttachmentResult:
    text: str
    conditions: dict[str, object]
    evidence: tuple[int, ...]
    count: int


def find_attachment(deps: Deps, ledger: Ledger, name: str, order: str, limit: int) -> AttachmentResult:
    attached = deps.read.mails_with_attachment(name, newest_first=order == "newest", limit=limit)
    found = list(attached.mails)
    matched = list(dict.fromkeys(name for _, names in found for name in names))[:20]
    conditions: dict[str, object] = dict(
        name=name,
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
    ledger.record_search(dict(tool=FIND_ATTACHMENT.name, **conditions))
    n = ledger.add_query(
        FIND_ATTACHMENT.name,
        conditions,
        len(found),
        mail_ids=[row.mail_id for row, _ in found],
        label="첨부 파일로 찾은 메일",
    )
    text, headers = _attachment_rows(ledger, attached, n)
    return AttachmentResult(text, conditions, (n, *headers), len(found))


def _attachment_rows(
    ledger: Ledger, attached: AttachmentMatches, query_number: int
) -> tuple[str, tuple[int, ...]]:
    """파일 순서는 지키고 다른 판 → 재첨부 번호 → 뒤쪽 파일 순으로 줄인다."""
    numbers: dict[tuple[int, str | None], int] = {}

    def number(row: MailRow) -> int:
        # 최초 실림은 발신일, 기존 목록은 수신일을 쓰므로 같은 메일도 날짜가 다를 수 있다.
        key = (row.mail_id, row.date)
        if key not in numbers:
            numbers[key] = ledger.add_meta(row.mail_id, row_header(row))
        return numbers[key]

    def first(row: MailRow) -> str:
        sender = row.sender_name or row.sender_address or "?"
        return f"[{number(row)}] ({mail_ref(row.mail_id)}·{day(row.date)}·{sender})"

    headers: list[str] = []
    repeats: list[list[str]] = []
    others: list[list[str]] = []
    omitted = 0
    for file in attached.files:
        similar = " (비슷한 이름)" if attached.match == "similar" else ""
        headers.append(f"첨부: {file.name}{version_text(file.version)}{similar} 처음 {first(file.first)}")
        repeats.append([f"[{number(r)}]" for r in file.mails if r.mail_id != file.first.mail_id])
        others.append([f"다른 판: {v.name}{version_text(v)} 처음 {first(v.first)}" for v in file.others[:5]])
        omitted += max(0, len(file.others) - 5)

    def render() -> str:
        blocks = []
        for head, again, versions in zip(headers, repeats, others, strict=True):
            blocks.append(head + (" 다시 실림 " + ", ".join(again) if again else ""))
            blocks.extend(versions)
        remainder = f"\n외 {omitted}개" if omitted else ""
        return f"조회 조건 [{query_number}], {len(attached.mails)}통\n" + "\n".join(blocks) + remainder

    max_chars = TOOL_RESULT_CHARS - len(DATA_BANNER) - 1
    for optional in (others, repeats):
        for lines in reversed(optional):
            while lines and len(render()) > max_chars:
                lines.pop()
                omitted += 1
    while headers and len(render()) > max_chars:
        headers.pop()
        repeats.pop()
        others.pop()
        omitted += 1
    return render()[:max_chars], tuple(numbers.values())


@dataclass(frozen=True)
class ImageAnswers:
    text: str
    evidence: tuple[int, ...] = ()
    images: tuple[int, ...] = ()
    questions: int = 0


def _numbered_image_answers(text: str, count: int) -> dict[int, str]:
    answers: dict[int, str] = {}
    for line in text.splitlines():
        if match := _IMAGE_LINE.fullmatch(line.strip()):
            n = int(match[1])
            if n <= count:
                # 번호가 두 번 나오면 어느 답이 그 이미지 것인지 확정할 수 없다.
                answers[n] = "" if n in answers else " ".join(match[2].split())[:_IMAGE_ANSWER_CHARS]
    return answers


def ask_image(
    mail_id: int,
    question: str,
    deps: Deps,
    ledger: Ledger,
    budget: Budget,
    check_cancel: Callable[[], None],
) -> ImageAnswers:
    ledger.record_search(dict(tool="ask_image", mail_id=mail_id, question=question))
    refs = deps.read.content_images(mail_id)[:_IMAGE_COUNT]
    if not refs:
        return ImageAnswers("내용 이미지 없음")
    content: list[str | dict[str, Any]] = [{"type": "text", "text": question}]
    sent: dict[int, int] = {}
    unreadable: set[int] = set()
    for index, ref in enumerate(refs):
        check_cancel()
        try:
            png = deps.read.image_png(mail_id, ref.blob_hash)
        except InterruptedError:
            raise
        except Exception:
            png = None
        if png is None:
            unreadable.add(index)
        else:
            number = len(sent) + 1
            sent[index] = number
            url = "data:image/png;base64," + base64.b64encode(png).decode("ascii")
            content.append({"type": "text", "text": f"이미지 {number}"})
            content.append({"type": "image_url", "image_url": {"url": url}})

    answers: dict[int, str] = {}
    model_failed = False
    if sent:
        check_cancel()
        try:
            result = deps.llm.call("qa_image", [HumanMessage(content=content)], time_left=budget.time_left())
            if result.status == "done":
                answers = _numbered_image_answers(result.text, len(sent))
            else:
                model_failed = True
        except InterruptedError:
            raise
        except Exception:
            answers, model_failed = {}, True

    header: dict[str, object] | None = None
    lines: list[str] = []
    evidence: list[int] = []
    images: list[int] = []
    for index, ref in enumerate(refs):
        check_cancel()
        name = (ref.name or "본문 이미지")[:100]
        answer = answers.get(sent.get(index, 0))
        if not answer:
            # 실패는 "이미지에 없음"과 구별한다(설계 규칙 14).
            if index in unreadable:
                lines.append(f"{name}: 이미지를 열지 못해 확인하지 못함")
            elif model_failed:
                lines.append(f"{name}: 이미지 모델의 응답을 받지 못해 확인하지 못함(내용이 없는 것이 아님)")
            else:
                lines.append(f"{name}: 확인하지 못함")
            continue
        if answer.lstrip("'\"‘“").startswith(_NOT_IN_IMAGE):
            lines.append(f"{name}: {_NOT_IN_IMAGE}")
            continue
        if header is None:
            rows = deps.read.rows([mail_id])
            header = row_header(rows[0]) if rows else {"mail_id": mail_id}
        n = ledger.add_image_answer(
            mail_id, ref.blob_hash, answer, question=question, header=header, attachment_id=ref.attachment_id
        )
        if n is None:
            continue
        evidence.append(n)
        image = ledger.add_image(mail_id, ref.blob_hash, (ref.description or name)[:300])
        images.append(image)
        lines.append(f"[{n}] {name}: {answer} (이미지 {image})")
    return ImageAnswers("\n".join(lines), tuple(evidence), tuple(images), len(sent))


class _State(TypedDict):
    messages: list[BaseMessage]
    calls: int
    pending: tuple[ToolCall, ...]
    done: bool
    retry: bool
    interim: bool


# 게이트웨이(QaLlm)의 입력 검사와 같은 몫을 빼고 남기는 여유. 둘이 어긋나면 탐색이 한도 안이라고 본
# 대화를 게이트웨이가 거부해(`qa_context_limit`) 탐색 전체가 실패한다(2026-11-23 문맥 16k 실측).
FIT_MARGIN = 50


def _tool_reserve(tools: Sequence[ToolSpec]) -> int:
    """게이트웨이가 도구 목록 몫으로 빼는 글자 수. 연결 종류를 모르므로 큰 쪽을 쓴다."""
    return max(len(json_instruction(tools, cli=cli)) for cli in (False, True))


def _size(messages: Sequence[BaseMessage]) -> int:
    return sum(message_chars(message) for message in messages)


def _latest_call(messages: Sequence[BaseMessage]) -> int:
    return next(
        (i for i in range(len(messages) - 1, -1, -1) if isinstance(messages[i], AIMessage)), len(messages)
    )


def _shorten(text: str, keep: int) -> str:
    return text[: keep - 1] + "…" if len(text) > keep and keep > 0 else text[:keep]


def _short_arg(value: Any) -> Any:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return text[:80] + "…" if len(text) > 80 else value


def _source_markers(text: str) -> list[str]:
    if not text.startswith(DATA_BANNER + "\n"):
        return []
    try:
        payload = json.loads(text[len(DATA_BANNER) + 1 :])
    except json.JSONDecodeError:
        # 최후 접기에서 줄인 이력은 이미 완전한 JSON이 아닐 수 있다.
        return []
    output = payload.get("output") if isinstance(payload, dict) else None
    return [match[0].rstrip() for match in _SOURCE_LINE.finditer(output)] if isinstance(output, str) else []


def _result_preview(text: str, keep: int, markers: Sequence[str], reserve: int) -> str:
    # 앞부분에 이미 남은 원천 표지의 몫은 본문을 더 남기는 데 쓴다.
    head_limit = keep - reserve
    while True:
        head = _shorten(text, head_limit)
        suffix = "".join("\n" + marker for marker in markers if marker + " " not in head)
        if head_limit == keep - len(suffix):
            return head + suffix
        head_limit = keep - len(suffix)


def _trim_recent(results: list[BaseMessage], start: int, excess: int, *, keep_sources: bool = False) -> int:
    """함께 받은 도구 결과의 앞부분을 골고루 남기고 호출 ID를 보존한다."""
    if excess <= 0:
        return 0
    # 짧은 결과는 그대로 두고 긴 결과부터 줄인다.
    tools = []
    for i in range(start, len(results)):
        if isinstance(results[i], ToolMessage):
            text = results[i].text
            markers = _source_markers(text) if keep_sources else []
            reserve = sum(len(marker) + 1 for marker in markers)
            minimum = min(len(text), len(DATA_BANNER) + 2 + reserve)
            tools.append((i, text, markers, reserve, minimum))
    low, high = 0, max((len(text) for _, text, _, _, _ in tools), default=0)

    def saved(ceiling: int) -> int:
        return sum(len(text) - max(minimum, min(ceiling, len(text))) for _, text, _, _, minimum in tools)

    while low < high:
        ceiling = (low + high + 1) // 2
        if saved(ceiling) >= excess:
            low = ceiling
        else:
            high = ceiling - 1
    spare = max(0, saved(low) - excess)
    for index, text, markers, reserve, minimum in tools:
        keep = max(minimum, min(low, len(text)))
        if spare and keep == low < len(text):
            keep += 1
            spare -= 1
        cut = len(text) - keep
        if cut:
            preview = _result_preview(text, keep, markers, reserve)
            results[index] = results[index].model_copy(update={"content": preview})
            excess -= cut
    return excess


def _interim_view(
    messages: Sequence[BaseMessage], summary: Callable[[], HumanMessage], limit: int
) -> tuple[list[BaseMessage], dict[str, int]]:
    instruction = HumanMessage(INTERIM_REPORT)
    before = _size(messages) + message_chars(instruction)
    starts = [i for i, message in enumerate(messages) if isinstance(message, AIMessage)]
    if before <= limit:
        return [*messages, instruction], {"before": before, "after": before, "batches": len(starts)}

    prefix = [messages[0], summary()]
    room = limit - _size(prefix) - message_chars(instruction)
    batches: list[list[BaseMessage]] = []
    end = len(messages)
    for start in reversed(starts):
        batch: list[BaseMessage] = [
            message for message in messages[start:end] if isinstance(message, AIMessage | ToolMessage)
        ]
        size = _size(batch)
        if size > room:
            if not batches:
                excess = _trim_recent(batch, 1, size - room, keep_sources=True)
                if excess > 0:
                    # 최신 묶음의 표지를 보존하고 정리 메시지의 뒷부분을 줄인다.
                    keep = max(0, message_chars(prefix[1]) - excess)
                    prefix[1] = HumanMessage(_shorten(prefix[1].text, keep))
                batches.append(batch)
            break
        batches.append(batch)
        room -= size
        end = start
    view = [*prefix, *(message for batch in reversed(batches) for message in batch), instruction]
    return view, {"before": before, "after": _size(view), "batches": len(batches)}


def _fit(
    messages: Sequence[BaseMessage], limit: int, events: list[dict[str, Any]] | None = None
) -> list[BaseMessage]:
    """오래 읽은 결과와 인자부터 줄인다. 원천 사전은 손대지 않는다."""
    result = list(messages)
    before = _size(messages)
    size = before
    latest = _latest_call(result)
    for index in range(latest):
        if size <= limit:
            break
        message = result[index]
        if isinstance(message, ToolMessage):
            text = DATA_BANNER + "\n이전에 읽은 자료. 원천 번호는 계속 유효하다."
            if len(message.text) > len(text):
                result[index] = message.model_copy(update={"content": text})
                size -= len(message.text) - len(text)
    # 호출 ID와 공급사 서명은 유지한다. 인자를 비우면 모델이 빈 호출을 따라 한다.
    for index, message in enumerate(result):
        if size <= limit:
            break
        if isinstance(message, AIMessage) and message.tool_calls:
            calls = [
                {**c, "args": {k: _short_arg(v) for k, v in c["args"].items()}} for c in message.tool_calls
            ]
            trimmed = message.model_copy(update={"tool_calls": calls})
            if (saved := message_chars(message) - message_chars(trimmed)) > 0:
                result[index] = trimmed
                size -= saved
    if size > limit:
        size = limit + _trim_recent(result, latest + 1, size - limit)
    # 최근 읽기의 앞부분과 초기 요청을 가능한 한 남긴다.
    if size > limit:
        for index in range(len(result) - 1, -1, -1):
            if size <= limit:
                break
            message = result[index]
            if isinstance(message, HumanMessage):
                keep = max(0, len(message.text) - (size - limit))
                result[index] = message.model_copy(update={"content": _shorten(message.text, keep)})
                size -= len(message.text) - keep
    if events is not None and size < before:
        folded = sum(old is not new for old, new in zip(messages, result, strict=True))
        events.append({"fold": folded, "before": before, "after": size})
    return result


def explore(
    task: str,
    *,
    deps: Deps,
    ledger: Ledger,
    budget: Budget,
    check_cancel: Callable[[], None],
    mail_ids: Sequence[int] | None = None,
    history: bool = False,
) -> EvidenceResult:
    sources: dict[int, Candidate] = {}
    headers: dict[int, dict[str, object]] = {}
    source_lines: dict[int, str] = {}
    source_paths: dict[int, str] = {}
    read_paths: dict[str, None] = {}
    quote_paths: dict[int, str] = {}
    quotes = ReportQuotes(sources, deps.read, ledger, check_cancel, deduplicate=True)
    numbers: list[int] = []
    quoted_mails: list[int] = []
    image_numbers: list[int] = []
    attachment_calls = 0
    attachment_results: dict[tuple[str, str, int], AttachmentResult] = {}
    image_results: dict[tuple[int, str], str] = {}
    note = ""
    # 진단 기록(T0): 도구 호출과 끝난 이유. 원문 번호마다 만든 도구를 적어 보고 근거의 출처 도구를 가린다.
    trace: dict[str, Any] = dict(
        calls=0,
        end="",
        capped=False,
        tools=[],
        reported=[],
        rejected_quotes=0,
        report_retries=0,
        interim_reports=0,
        interim_registered_quotes=0,
        rebuild_count=0,
        fold_count=0,
        report_registered_quotes=0,
    )
    events: list[dict[str, Any]] | None = [] if history else None
    shell = ShellRunner(deps.read, budget.time_left, check_cancel)

    def version(digest: str, _room: int) -> str | None:
        entry = register_version(deps.read, ledger, digest, tool="sh")
        if entry is None:
            return None
        if entry.number not in numbers:
            numbers.append(entry.number)
        return entry.note()

    def show_source(block: SourceBlock, room: int) -> tuple[str, str] | None:
        n = len(sources) + 1
        original, first = block.original, block.line
        prefix = source_prefix(n, original.part, block.location)
        if room <= len(prefix):
            return None
        visible = original.text[: room - len(prefix)]
        if not visible.strip():
            # 잘린 덩어리에 근거 글자가 남지 않으면 원천 번호도 내보내지 않는다.
            return None
        sources[n] = replace(original, text=visible)
        header = row_header(original.row)
        if block.filename is not None:
            header.update(file_header(block.filename, None))
        headers[n] = header
        last = first.number + len(visible.splitlines()) - 1
        source_lines[n] = str(first.number) if first.number == last else f"{first.number}-{last}"
        source_paths[n] = first.path
        return prefix, visible

    def read_path(path: str) -> None:
        read_paths[path] = None

    def render(output: Output, room: int) -> ShellPage:
        page = shell.render(
            output.lines, room, show_source, read_path, collect_mails=deps.observe_activity_mails is not None
        )
        if deps.observe_activity_mails is not None:
            deps.observe_activity_mails(page.mail_ids)
        return page

    def execute_image(call: ToolCall) -> dict[str, Any]:
        raw, question = call.args.get("mail_id"), call.args.get("question")
        try:
            ref = parse_ref(raw)
        except ValueError:
            ref = None
        if ref is not None and ref.kind != "mail":
            return dict(error=IMAGE_NEEDS_MAIL, image_questions=0)
        mail_id = ref.id if ref is not None else 0
        if (
            call.args.keys() != {"mail_id", "question"}
            or ref is None
            or not 1 <= mail_id < 2**63
            or not isinstance(question, str)
            or not 1 <= len(question) <= _IMAGE_QUESTION_CHARS
        ):
            return dict(error="ask_image의 메일 번호와 질문을 확인하세요", image_questions=0)
        # 탐색당 횟수 한도는 없다(2026-11-29 사용자 결정). 같은 메일·질문은 앞 답을 다시 준다.
        key = mail_id, " ".join(question.split())
        if key in image_results:
            return dict(output=image_results[key], image_questions=0, repeated=True)
        result = ask_image(mail_id, question, deps, ledger, budget, check_cancel)
        if deps.observe_activity_mails is not None and result.questions:
            deps.observe_activity_mails((mail_id,))
        image_results[key] = result.text
        numbers.extend(result.evidence)
        image_numbers.extend(result.images)
        trace["reported"].extend(dict(n=n, tool="ask_image", method="image_answer") for n in result.evidence)
        return dict(output=result.text, image_questions=result.questions, evidence=result.evidence)

    def execute_attachment(call: ToolCall) -> dict[str, Any]:
        nonlocal attachment_calls
        name = call.args.get("name")
        order = call.args.get("order", "oldest")
        limit = call.args.get("limit", 20)
        if (
            call.args.keys() - {"name", "order", "limit"}
            or type(name) is not str
            or not 1 <= len(name) <= 200
            or type(order) is not str
            or order not in ("oldest", "newest")
            or type(limit) is not int
            or not 1 <= limit <= 50
        ):
            return dict(error="find_attachment의 이름, 순서, 메일 수를 확인하세요")
        if attachment_calls >= _FIND_ATTACHMENT_LIMIT:
            return dict(error=f"find_attachment는 탐색당 {_FIND_ATTACHMENT_LIMIT}번까지 쓸 수 있습니다")
        attachment_calls += 1
        key = name, order, limit
        if key in attachment_results:
            cached = attachment_results[key]
            return dict(output=cached.text, total=cached.count, repeated=True)
        result = find_attachment(deps, ledger, name, order, limit)
        if deps.observe_activity_mails is not None:
            deps.observe_activity_mails(ledger.evidence_mails(result.evidence))
        attachment_results[key] = result
        numbers.extend(result.evidence)
        trace["reported"].extend(
            dict(n=n, tool=call.name, method=ledger.get(n).kind) for n in result.evidence
        )
        return dict(output=result.text, total=result.count, evidence=result.evidence)

    def execute(call: ToolCall) -> dict[str, Any]:
        if call.name == FIND_ATTACHMENT.name:
            return execute_attachment(call)
        if call.name == "ask_image":
            return execute_image(call)
        return shell.execute(call, render, version, limit=PAGE_CHARS)

    def record_quotes(
        call: ToolCall, *, retry: bool = False, interim: bool = False
    ) -> str | dict[str, Any] | None:
        nonlocal note
        report_note = str(call.args.get("note", ""))
        if not interim and (report_note or not retry):
            note = report_note[:NOTE_CHARS]
        raw = call.args.get("quotes")
        items = raw if isinstance(raw, list) else []
        entries = list(
            quotes.register(items[:_QUOTE_CALL_LIMIT], headers, retry=retry, source_limit=_QUOTES_PER_SOURCE)
        )
        registered = 0
        for entry in entries:
            if entry.registered is not None and not entry.duplicate:
                registered += 1
                numbers.append(entry.registered)
                quote_paths[entry.registered] = source_paths[entry.source]
                quoted_mails.append(sources[entry.source].row.mail_id)
                trace["reported"].append(
                    {"n": entry.registered, "source": entry.source, "tool": "sh", "method": "quote"}
                )
        excess = len(items) - len(entries)
        rejected = sum(entry.reason is not None for entry in entries) + excess
        trace["rejected_quotes"] += rejected
        counter = "interim_registered_quotes" if interim else "report_registered_quotes"
        trace[counter] += registered
        if events is not None:
            records = [entry.explore_event() for entry in entries]
            records.extend(
                dict(
                    source=item.get("source") if isinstance(item, dict) else None,
                    quote=item.get("quote") if isinstance(item, dict) else None,
                    registered=None,
                    reason=f"한 번에 인용 {_QUOTE_CALL_LIMIT}개까지만 받습니다.",
                )
                for item in items[_QUOTE_CALL_LIMIT:]
            )
            events.append(
                {"interim_report": records} if interim else {"report": records, "note": report_note}
            )
        if interim:
            reasons = list(dict.fromkeys(e.detail for e in entries if e.detail is not None))
            if excess:
                reasons.append(f"한 번에 인용 {_QUOTE_CALL_LIMIT}개까지만 받습니다.")
            details = "(" + "; ".join(reasons) + ")" if reasons else ""
            return f"중간 보고를 받았다. 등록 {registered}개, 거부 {rejected}개{details}. 탐색을 이어 간다."
        if retry:
            return None
        return report_feedback(
            entries, "거부된 인용을 고쳐 report로 한 번 더 내세요.", source_lines=source_lines, excess=excess
        )

    def limit_for(tools: Sequence[ToolSpec]) -> int:
        return max(
            0,
            deps.llm.input_chars("qa_explore", body_only=True, ratio=DEFAULT_RATIO)
            - _tool_reserve(tools)
            - FIT_MARGIN,
        )

    def next_turn(state: _State) -> tuple[tuple[ToolSpec, ...], bool]:
        last = not state["retry"] and state["calls"] >= EXPLORE_STEPS
        return ((REPORT,) if last or state["retry"] else explore_specs(deps.tools.off(EXPLORE.stage))), last

    def prepare(state: _State) -> dict[str, bool]:
        messages = state["messages"]
        tools, last = next_turn(state)
        size = _size(messages)
        next_size = size + (len(REPORT_ONLY) if last else 0)
        if budget.time_left() <= 0 or next_size * 10 <= limit_for(tools) * 7:
            return {"interim": False}
        return {"interim": True}

    def model_call(
        messages: list[BaseMessage], tools: tuple[ToolSpec, ...], *, interim: bool = False
    ) -> LlmResult:
        check_cancel()
        baseline = deps.llm.usage() if events is not None else None
        with activity_step(deps.activity, "explore_model", trace=deps.trace, agent="explore") as activity:
            result = deps.llm.call("qa_explore", messages, tools=tools, time_left=budget.time_left())
            check_cancel()
            activity["status"] = result.status
            if result.message is not None and result.tool_calls:
                activity_text(deps.activity, result.text)
        trace["calls"] += 1
        if events is not None and baseline is not None:
            event: dict[str, Any] = {
                "call": trace["calls"],
                "tool_calls": [{"name": c.name, "args": c.args} for c in result.tool_calls],
                "tokens": (deps.llm.usage() - baseline).as_dict(),
            }
            if interim:
                event["interim"] = True
            if result.text:
                event["text"] = result.text
            events.append(event)
        return result

    def summary_message(feedback: str | None = None) -> HumanMessage:
        lines = [DATA_BANNER, "원천 번호는 계속 유효하다.", "등록된 근거"]
        for number in numbers:
            check_cancel()
            evidence = ledger.get(number)
            path = quote_paths.get(number)
            if path is None and evidence.mail_id is not None:
                path = deps.read.okf_mail_path(evidence.mail_id)
            excerpt = evidence.text or str(evidence.header.get("subject", evidence.label))
            quote = _shorten(" ".join(excerpt.split()), 160)
            lines.append(f"[{number}] {path or evidence.tool or '조회'} · {quote}")
        lines.extend(
            ["이미 읽은 경로", "이 목록의 경로를 다시 읽지 말고 필요한 줄만 sed -n으로 연다.", *read_paths]
        )
        if feedback is not None:
            lines.extend(["최종 보고를 고칠 항목", feedback])
        return HumanMessage("\n".join(lines))

    def interim_report(state: _State) -> dict[str, Any]:
        messages = state["messages"]
        if budget.time_left() <= 0:
            return {"interim": False}
        report_limit = limit_for((REPORT,))
        view, sizes = _interim_view(messages, summary_message, report_limit)
        if events is not None:
            events.append({"interim_view": sizes})
        feedback = None
        if sizes["after"] <= report_limit:
            trace["interim_reports"] += 1
            result = model_call(view, (REPORT,), interim=True)
            pending = result.tool_calls
            if result.status == "done" and pending and all(call.name == REPORT.name for call in pending):
                ai = history_message(result.message, pending)
                responses = [
                    ToolMessage(str(record_quotes(call, interim=True)), tool_call_id=call.id, name=call.name)
                    for call in pending
                ]
                messages = [*messages, ai, *responses]
                # 중간 보고 뒤에도 최종 보고에서 거부된 이유를 재보고에 전한다.
                if state["retry"]:
                    feedback = state["messages"][-1].text
            elif events is not None:
                events.append(
                    {
                        "interim_report": [],
                        "reason": "invalid_report" if result.status == "done" else "failed",
                    }
                )
        elif events is not None:
            events.append({"interim_skipped": "minimum_view_too_long"})
        recent = [m for m in messages[_latest_call(messages) :] if isinstance(m, AIMessage | ToolMessage)]
        rebuilt = [messages[0], summary_message(feedback), *recent]
        tools, last = next_turn(state)
        target = (limit_for(tools) * 4) // 10 - (len(REPORT_ONLY) if last else 0)
        _trim_recent(rebuilt, 3, _size(rebuilt) - target)
        trace["rebuild_count"] += 1
        if events is not None:
            events.append({"rebuild": {"before": _size(messages), "after": _size(rebuilt)}})
        return {"messages": rebuilt, "interim": False}

    def agent(state: _State) -> dict[str, Any]:
        check_cancel()
        retry = state["retry"]

        def stop(reason: str, **updates: object) -> dict[str, Any]:
            if retry:
                if events is not None:
                    events.append({"retry_end": reason})
            else:
                trace["end"] = reason
            return {"done": True, "pending": (), **updates}

        if budget.time_left() <= 0:
            return stop("time")
        tools, last = next_turn(state)
        trace["capped"] = trace["capped"] or last
        if last and events is not None:
            events.append({"report_only": True})
        limit = limit_for(tools)
        history_limit = max(0, limit - len(REPORT_ONLY)) if last else limit
        messages = state["messages"]
        if _size(messages) > history_limit:
            folds: list[dict[str, Any]] = []
            messages = _fit(messages, history_limit, folds)
            trace["fold_count"] += len(folds)
            if events is not None:
                events.extend(folds)
        if last:
            # 도구 목록만 바꾸면 모델이 이력대로 읽기 도구를 또 부를 수 있다.
            messages = [*messages, HumanMessage(REPORT_ONLY)]
        if _size(messages) > limit:
            return stop("too_long")
        if retry:
            trace["report_retries"] += 1
            if events is not None:
                events.append({"report_retry": True})
        result = model_call(messages, tools)
        calls = state["calls"] + 1
        pending = result.tool_calls
        if result.status != "done":
            return stop("failed", calls=calls)
        if len(pending) == 1 and pending[0].name == "report":
            with activity_step(deps.activity, "report", trace=deps.trace, agent="explore"):
                feedback = record_quotes(pending[0], retry=retry)
            if not retry:
                trace["end"] = "report_after_cap" if last else "report"
            if feedback is not None:
                ai = history_message(result.message, pending)
                response = ToolMessage(
                    json.dumps(feedback, ensure_ascii=False), tool_call_id=pending[0].id, name="report"
                )
                return {"messages": [*messages, ai, response], "calls": calls, "pending": (), "retry": True}
            return {"calls": calls, "done": True, "pending": ()}
        if retry or last:
            return stop("invalid_retry" if retry else "cap", calls=calls)
        if result.rejected:
            # 게이트웨이가 받지 않은 호출(없는 도구·깨진 형식)은 이유를 알려 다시 부르게 한다(규칙 14).
            reasons = "; ".join(result.rejected)
            rejection = HumanMessage(
                f"도구 호출을 받아들이지 않았습니다: {reasons}. 이유를 고쳐 다시 부르세요."
            )
            return {"messages": [*messages, rejection], "calls": calls, "pending": ()}
        if not pending:
            return {
                "messages": [*messages, HumanMessage("읽기 도구 또는 report 도구로만 답하세요")],
                "calls": calls,
                "pending": (),
            }
        pending = tuple(pending[:3])
        # 모델이 돌려준 응답 원본을 복사해 이력에 넣는다(생각 서명 등 공급사 값을 지킨다).
        ai = history_message(result.message, pending)
        return {"messages": [*messages, ai], "calls": calls, "pending": pending}

    def tools(state: _State) -> dict[str, Any]:
        messages = list(state["messages"])
        for call in state["pending"]:
            check_cancel()
            if budget.time_left() <= 0:
                trace["end"] = "time"
                return {"done": True, "pending": (), "messages": messages}
            first = len(sources) + 1
            with activity_step(
                deps.activity, call.name, call.args, trace=deps.trace, agent="explore"
            ) as activity:
                payload = execute(call)
                made = list(range(first, len(sources) + 1))
                entry = _trace_call(call, payload, made)
                trace["tools"].append(entry)
                commands = payload.get("commands")
                payload = {key: value for key, value in payload.items() if key != "commands"}
                check_cancel()
                activity["status"] = "failed" if entry["error"] else "done"
                if isinstance(hits := entry.get("hits"), int):
                    activity["count"] = hits
                output = DATA_BANNER + "\n" + json.dumps(localize_dates(payload), ensure_ascii=False)
                if deps.trace is not None:
                    activity["trace_output"] = dict(
                        text=output,
                        exit_status=payload.get("status"),
                        total_lines=payload.get("total"),
                        commands=commands,
                        sources=made,
                        error=payload.get("error"),
                    )
            messages.append(ToolMessage(output, tool_call_id=call.id, name=call.name))
            if events is not None:
                events.append(
                    {
                        "tool": call.name,
                        "args": call.args,
                        "output": output,
                        "sources": made,
                        "error": entry["error"],
                        "hits": entry.get("hits"),
                        **({"image_questions": entry["image_questions"]} if call.name == "ask_image" else {}),
                    }
                )
        return {"messages": messages, "pending": ()}

    graph = StateGraph(_State)
    graph.add_node("prepare", prepare)
    graph.add_node("interim_report", interim_report)
    graph.add_node("agent", agent)
    graph.add_node("tools", tools)
    graph.add_edge(START, "prepare")
    graph.add_conditional_edges("prepare", lambda s: "interim_report" if s["interim"] else "agent")
    graph.add_edge("interim_report", "agent")
    graph.add_conditional_edges("agent", lambda s: END if s["done"] else "tools")
    graph.add_conditional_edges("tools", lambda s: END if s["done"] else "prepare")
    check_cancel()
    if budget.time_left() <= 0:
        trace["end"] = "time"
        if events is not None:
            events.append({"end": "time"})
        return EvidenceResult(trace=trace, history=events)
    starts = []
    missing = []
    for row in deps.read.rows(mail_ids or ()):
        check_cancel()
        path = deps.read.okf_mail_path(row.mail_id)
        if path is None:
            # 기록 전용 메일 등은 문서 묶음에 없다(2026-12-05). 없는 파일을 찾아 헤매지 않게 알린다.
            missing.append(mail_ref(row.mail_id))
        else:
            if deps.observe_activity_mails is not None:
                deps.observe_activity_mails((row.mail_id,))
            sender = row.sender_name or row.sender_address or ""
            starts.append(
                f"{path} · {row.subject[:300]} · {row.date or ''} · {sender[:254]} · {mail_ref(row.mail_id)}"
            )
    hint = (
        "\n".join(["시작 메일 (" + DATA_BANNER + ")", *starts])
        if starts
        else "sh의 find나 grep으로 시작하세요"
    )
    if missing:
        hint += "\n탐색 문서 없음: " + ", ".join(missing)
    messages: list[BaseMessage] = [HumanMessage(f"요청: {task}\n{hint}")]
    graph.compile().invoke(
        {"messages": messages, "calls": 0, "pending": (), "done": False, "retry": False, "interim": False},
        {"recursion_limit": 4 * (EXPLORE_STEPS + 2) + 3},
    )
    check_cancel()
    if events is not None:
        events.append({"end": trace["end"]})
    return EvidenceResult(
        tuple(numbers),
        (*image_numbers, *register_images(deps, ledger, quoted_mails, check_cancel)),
        note=note,
        # 모델 응답 실패로 끝난 탐색은 근거 없음이 아니다(규칙 14).
        failed="explore" if trace["end"] == "failed" else "",
        trace=trace,
        history=events,
    )


def _trace_call(call: ToolCall, payload: Mapping[str, object], made: list[int]) -> dict[str, object]:
    args: dict[str, object] = {"commands": payload.get("commands", [])}
    if call.name == "ask_image":
        args = {}
        if type(mail_id := call.args.get("mail_id")) is int:
            args["mail_id"] = mail_id
        if isinstance(question := call.args.get("question"), str):
            args["question"] = question[:_IMAGE_QUESTION_CHARS]
    elif call.name == FIND_ATTACHMENT.name:
        args = {}
        if isinstance(name := call.args.get("name"), str):
            args["name"] = name[:200]
        if isinstance(order := call.args.get("order"), str):
            args["order"] = order[:6]
        if type(limit := call.args.get("limit")) is int:
            args["limit"] = limit
    elif isinstance(command := call.args.get("command"), str):
        args["command"] = command[:COMMAND_CHARS]
    entry: dict[str, object] = {"tool": call.name, "args": args, "sources": made, "error": "error" in payload}
    if call.name == "ask_image":
        entry["image_questions"] = payload["image_questions"]
    total = payload.get("total")
    if type(total) is int:
        entry["hits"] = total
    if payload.get("repeated") is True:
        entry["repeated"] = True
    return entry
