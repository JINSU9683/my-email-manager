"""메인 에이전트의 읽기 전용 도구. 모델 인자와 결과 크기를 여기서 제한한다."""

import ast
import base64
import json
import re
from collections.abc import Callable, Iterable
from dataclasses import asdict
from datetime import date
from typing import Any

from langchain_core.messages import HumanMessage

from mailmgr.core.llm.tools import ToolCall, ToolSpec
from mailmgr.features.qa.domain.ledger import Ledger
from mailmgr.features.qa.domain.limits import Budget
from mailmgr.features.qa.evidence import find_evidence
from mailmgr.features.qa.inquiry import unreplied
from mailmgr.features.qa.ports import Deps, EvidenceResult, MailQuery, MailRow
from mailmgr.features.qa.reader import DATA_BANNER, explore, row_header

TOOL_RESULT_CHARS = 3000
IMAGE_STAGE = "qa_image"
MAX_IMAGE_QUESTIONS = 5  # 한 번에 묻는 내용 이미지 수
IMAGE_ANSWER_CHARS = 400  # 다섯 답이 도구 결과 한도 안에 들어가는 길이
NOT_IN_IMAGE = "이 이미지에 없음"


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
    "folders": {"type": "array", "items": {"type": "string", "pattern": "^[1-9][0-9]*$"}},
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
        "find_evidence",
        "내용을 하이브리드 검색해 실제 근거 문장을 찾는다",
        {
            "query": _STRING,
            "variants": {"type": "array", "maxItems": 3, "items": _STRING},
            "date_from": _DATE,
            "date_to": _DATE,
            "people": {"type": "array", "maxItems": 5, "items": _STRING},
            "in_attachments": {"type": "boolean", "default": True},
        },
        "query",
    ),
    _spec(
        "explore",
        "메일·스레드·첨부 원문 또는 OKF에서 근거를 읽는다",
        {"task": _STRING, "mail_id": _MAIL},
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
    _spec("get_thread", "스레드를 보낸 순서로 조회한다", {"mail_id": _MAIL}, "mail_id"),
    _spec(
        "find_attachment",
        "파일 이름 일부로 그 파일(같은 내용 포함)이 첨부된 메일을 보낸 순서로 찾는다",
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
        if len(value) > schema.get("maxItems", 100):
            raise ValueError("invalid_argument")
        for item in value:
            _validate(item, schema["items"])
    if kind == "object":
        properties = schema["properties"]
        if set(value) - set(properties) or any(key not in value for key in schema["required"]):
            raise ValueError("invalid_argument")
        for key, item in value.items():
            _validate(item, properties[key])


def validate_call(call: ToolCall) -> None:
    spec = next((s for s in MAIN_TOOLS if s.name == call.name), None)
    if spec is None:
        raise ValueError("invalid_tool")
    _validate(call.args, spec.parameters)
    if call.args.get("date_from", "") > call.args.get("date_to", "9999-12-31"):
        raise ValueError("invalid_date_range")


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
        validate_call(call)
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
        validate_call(call)
    except (SyntaxError, ValueError, TypeError, OverflowError, MemoryError, RecursionError):
        return None
    return call


def bounded(text: str) -> str:
    prefix = DATA_BANNER + "\n"
    return prefix + text[: TOOL_RESULT_CHARS - len(prefix)]


class Executor:
    def __init__(self, deps: Deps, ledger: Ledger, budget: Budget, check_cancel: Callable[[], None]) -> None:
        self.deps, self.ledger, self.budget, self.check_cancel = deps, ledger, budget, check_cancel
        self.notices: list[str] = []
        self.steps: list[dict[str, object]] = []

    def _evidence(self, result: EvidenceResult) -> str:
        self.notices.extend(result.notices)
        lines = []
        for n in result.evidence:
            e = self.ledger.get(n)
            lines.append(f"[{n}] {json.dumps(e.header, ensure_ascii=False)}\n{e.text}")
        for n in result.images:
            image = self.ledger.image(n)
            lines.append(f"이미지 {n}: 메일 {image.mail_id} {image.description}")
        if not lines:
            lines.append("근거 없음. 찾아본 조건: " + json.dumps(self.ledger.searched, ensure_ascii=False))
        lines.append(f"다시 검색 사용: {self.ledger.research_used}")
        return bounded("\n".join(lines))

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

    def execute(self, call: ToolCall) -> str:
        self.check_cancel()
        started = self.budget.elapsed
        try:
            validate_call(call)
        except (ValueError, TypeError, OverflowError):
            return bounded("도구 인자가 올바르지 않습니다")
        args = call.args
        shared: dict[str, Any] = dict(
            deps=self.deps, ledger=self.ledger, budget=self.budget, check_cancel=self.check_cancel
        )
        if call.name == "find_evidence":
            text = self._evidence(find_evidence(**args, **shared))
        elif call.name == "explore":
            text = self._evidence(explore(**args, **shared))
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
            conditions = dict(name=args["name"], order=order, match=attached.match, matched_files=matched)
            self.ledger.record_search(dict(tool=call.name, **conditions))
            n = self.ledger.add_query(
                call.name,
                conditions,
                len(found),
                mail_ids=[row.mail_id for row, _ in found],
                label="첨부 파일로 찾은 메일",
            )
            text = self._rows(
                [row for row, _ in found],
                n,
                [names for _, names in found],
                similar=attached.match == "similar",
            )
        elif call.name == "ask_image":
            text = self._ask_image(args["mail_id"], args["question"])
        elif call.name in {"count_mails", "list_mails", "get_thread"}:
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
            conditions = asdict(query) if call.name != "get_thread" else dict(args)
            self.ledger.record_search(dict(tool=call.name, **conditions))
            if call.name == "count_mails":
                count = self.deps.read.count_mails(query)
                n = self.ledger.add_query(
                    call.name,
                    conditions,
                    count,
                    mailbox_filter=self.deps.read.mailbox_filter(query),
                    label="메일 수",
                )
                text = bounded(f"조회 조건 [{n}]: {count}통")
            else:
                rows = (
                    self.deps.read.thread_of(args["mail_id"])
                    if call.name == "get_thread"
                    else self.deps.read.list_mails(
                        query,
                        newest_first=args.get("order", "newest") == "newest",
                        limit=args.get("limit", 20),
                    )
                )
                n = self.ledger.add_query(
                    call.name,
                    conditions,
                    len(rows),
                    mail_ids=[r.mail_id for r in rows],
                    mailbox_filter=self.deps.read.mailbox_filter(query)
                    if call.name == "list_mails"
                    else None,
                    label="메일 목록" if call.name == "list_mails" else "스레드",
                )
                text = self._rows(rows, n)
        else:
            text = bounded("submit_answer는 단독으로 호출하세요")
        self.check_cancel()
        self.steps.append(
            dict(
                tool=call.name,
                conditions=dict(args),
                seconds=round(self.budget.elapsed - started, 3),
                evidence_count=len(self.ledger.numbers),
                research_count=self.ledger.research_used,
            )
        )
        return text
