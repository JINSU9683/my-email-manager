"""스레드 카드의 입력 조립·응답 검증. 저장소나 모델을 알지 않는 순수 규칙."""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, TypeGuard

from mailmgr.core.markdown.excerpt import find_excerpt

FORMAT = 1
SUMMARY_CHARS, LINE_CHARS, TEXT_CHARS = 200, 100, 120
DETAIL_CHARS = 600
SENTENCE_END = re.compile(r"""[.!?。！？]+["'”’」』)\]]*(?=\s|[가-힣]|$)""")
QUOTE_MIN, QUOTE_MAX = 8, 200
MAX_ITEMS = 4
BODY_CHARS, FILE_CHARS, MAX_FILES, MAX_PEOPLE = 3000, 200, 5, 10
ROLES = ("request", "answer", "report", "decision", "notice", "forward", "ack", "other")
KINDS = ("decision", "change", "result", "action")
REMINDER = (
    "JSON 객체 하나만 답한다. summary는 200자, mails의 line은 100자 이내이며 모든 메일 번호의 줄을 쓴다."
)
DETAIL_REMINDER = "자료에서 확인한 내용을 한국어 600자 이내의 문장으로만 답한다."


@dataclass(frozen=True)
class Member:
    n: int
    mail_id: int
    when: str
    sender: str
    recipients: tuple[str, ...]
    mine: bool
    parent_n: int | None
    restored: bool
    body: str
    source: str
    files: tuple[tuple[str, str], ...]
    at: str = ""
    file_hash: str = ""


@dataclass(frozen=True)
class Line:
    n: int
    line: str
    role: str


@dataclass(frozen=True)
class Item:
    kind: str
    text: str
    n: int
    quote: str
    owner: str = ""
    due: str = ""
    state: str = ""
    state_n: int | None = None
    state_quote: str = ""


@dataclass(frozen=True)
class Card:
    summary: str
    state: str
    state_n: int | None
    state_quote: str
    lines: tuple[Line, ...]
    items: tuple[Item, ...]
    dropped: int


def _plain_text(text: str) -> str:
    text = re.sub(r"!\[[^\]]*\]\([^\n]*?\)", "", text)
    text = re.sub(r"\[([^\]]*)\]\([^\n]*?\)", r"\1", text)
    text = re.sub(r"<[^>]*>", "", text)
    text = "".join(c for c in text if c.isspace() or unicodedata.category(c) not in {"Cc", "Cf"})
    return " ".join(text.split())


def sanitize(text: str, limit: int) -> str:
    """실행 가능한 표기와 제어 문자를 없애고 저장할 평문 길이를 제한한다."""
    return _plain_text(text)[: max(0, limit)]


def detail_reply(reply: str) -> tuple[str, bool]:
    text = _plain_text(re.sub(r"[\ud800-\udfff]", "", reply))
    if not text:
        raise ValueError("card_detail_empty")
    if len(text) <= DETAIL_CHARS:
        return text, False
    # 한도 바로 다음 글자까지 살펴 소수점처럼 이어지는 기호를 문장 끝으로 보지 않는다.
    ends = (match.end() for match in SENTENCE_END.finditer(text, 0, DETAIL_CHARS + 1))
    boundary = max((end for end in ends if end <= DETAIL_CHARS), default=DETAIL_CHARS)
    return text[:boundary], True


def wrap(material: str, reminder: str = REMINDER) -> str:
    return f"<자료>\n{material}\n</자료>\n{reminder}"


def mail_block(member: Member, body: str) -> str:
    """메일 한 통의 머리말·본문·파일 설명 덩어리."""
    to = member.recipients[0] if member.recipients else ""
    if len(member.recipients) == 2:
        to = ", ".join(member.recipients)
    elif len(member.recipients) > 2:
        to += f" 외 {len(member.recipients) - 1}명"
    line = f"[{member.n}] {member.when} {member.sender} → {to}"
    if member.mine:
        line += " (내가 보냄)"
    if member.parent_n is not None:
        line += f" ([{member.parent_n}]에 회신)"
    if member.restored:
        line += " (복원된 메일)"
    return "\n".join(
        [line, body] + [f"파일: {name} - {desc[:FILE_CHARS]}" for name, desc in member.files[:MAX_FILES]]
    )


def assemble(title: str, people: Sequence[str], members: Sequence[Member], budget: int) -> tuple[str, bool]:
    """기본 한도 → 가운데 200자 → 첫 메일 1000자 → 오래된 가운데 생략 순서."""
    header = f"스레드 제목: {title}\n참여자: {', '.join(people[:MAX_PEOPLE])}"
    bodies = [re.sub(r"!\[[^\]]*\]\([^\n]*?\)", "", m.body) for m in members]
    truncated = len(people) > MAX_PEOPLE or any(
        len(body) > BODY_CHARS
        or len(m.files) > MAX_FILES
        or any(len(desc) > FILE_CHARS for _, desc in m.files[:MAX_FILES])
        for m, body in zip(members, bodies, strict=True)
    )
    bodies = [b[:BODY_CHARS] for b in bodies]
    omitted: set[int] = set()

    def render() -> str:
        parts = [header]
        skipped = 0
        for i, m in enumerate(members):
            if i in omitted:
                skipped += 1
                continue
            if skipped:
                parts.append(f"(메일 {skipped}통 생략)")
                skipped = 0
            parts.append(mail_block(m, bodies[i]))
        return "\n\n".join(parts)

    budget = max(0, budget)
    text = render()
    if len(text) <= budget:
        return text, truncated
    middle = range(1, max(1, len(members) - 3))
    for i in middle:
        bodies[i] = bodies[i][:200]
    text = render()
    if len(text) <= budget:
        return text, True
    if bodies:
        bodies[0] = bodies[0][:1000]
    text = render()
    for i in middle:
        if len(text) <= budget:
            break
        omitted.add(i)
        text = render()
    # 보호한 첫·마지막 메일만으로도 넘는 극단적인 예산에는 글 자체를 자른다.
    return text[:budget], True


def _str(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _rows(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _number(value: Any, numbers: Mapping[int, Any] | range) -> TypeGuard[int]:
    return type(value) is int and value in numbers


def check_reply(reply: str, member_count: int) -> dict[str, Any]:
    """게이트웨이 재시도 사유만 거절한다. 항목의 사실 검증은 build_card가 맡는다."""
    data = json.loads(reply)
    if not isinstance(data, dict):
        raise ValueError("card_json")
    string_fields = ("summary", "state")
    list_fields = ("mails", "decisions", "changes", "results", "action_items")
    if (
        any(key in data and not isinstance(data[key], str) for key in string_fields)
        or any(key in data and not isinstance(data[key], list) for key in list_fields)
        or ("state_basis" in data and not isinstance(data["state_basis"], dict))
    ):
        raise ValueError("card_json_types")
    if not 1 <= len(data.get("summary", "").strip()) <= SUMMARY_CHARS:
        raise ValueError("card_summary")
    seen = set()
    for row in _rows(data.get("mails")):
        if not isinstance(row, dict):
            continue
        line = _str(row.get("line"))
        if len(line) > LINE_CHARS:
            raise ValueError("card_line")
        n = row.get("n")
        if _number(n, range(1, member_count + 1)) and line.strip():
            seen.add(n)
    if member_count and (member_count - len(seen)) * 2 >= member_count:
        raise ValueError("card_missing_lines")
    return data


def _basis(
    row: Mapping[str, Any], members: Mapping[int, Member], n_key: str = "n", quote_key: str = "quote"
) -> tuple[int | None, str]:
    n, raw = row.get(n_key), _str(row.get(quote_key))
    if not _number(n, members) or not QUOTE_MIN <= len(raw) <= QUOTE_MAX:
        return None, ""
    quote = sanitize(raw, QUOTE_MAX)
    if not QUOTE_MIN <= len(quote) <= QUOTE_MAX or not find_excerpt(members[n].source, quote):
        return None, ""
    return n, quote


def build_card(data: Mapping[str, Any], members: Sequence[Member], people: Sequence[str]) -> Card:
    sources = {m.n: m for m in members}
    lines: list[Line] = []
    seen: set[int] = set()
    dropped = 0
    for row in _rows(data.get("mails")):
        if not isinstance(row, Mapping):
            dropped += 1
            continue
        n = row.get("n")
        line = sanitize(_str(row.get("line")), LINE_CHARS)
        if not _number(n, sources) or n in seen or not line:
            dropped += 1
            continue
        seen.add(n)
        role = _str(row.get("role"))
        lines.append(Line(n, line, role if role in ROLES else "other"))
    state = _str(data.get("state"))
    if state not in ("open", "resolved", "unknown"):
        state = "unknown"
    basis = data.get("state_basis")
    state_n, state_quote = _basis(basis, sources) if isinstance(basis, Mapping) else (None, "")
    if state == "open" and state_n is None:
        state = "unknown"
    if state == "unknown":
        state_n, state_quote = None, ""
    items: list[Item] = []
    for key, kind in zip(("decisions", "changes", "results", "action_items"), KINDS, strict=True):
        count = 0
        for row in _rows(data.get(key)):
            if not isinstance(row, Mapping):
                dropped += 1
                continue
            n, quote = _basis(row, sources)
            text = sanitize(_str(row.get("text")), TEXT_CHARS)
            if n is None or not text or count >= MAX_ITEMS:
                dropped += 1
                continue
            owner = due = item_state = sq = ""
            sn = None
            if kind == "action":
                owner = sanitize(_str(row.get("owner")), TEXT_CHARS)
                if not owner or not any(owner in p for p in people):
                    owner = ""
                due = sanitize(_str(row.get("due")), TEXT_CHARS)
                item_state = _str(row.get("state"))
                if item_state not in ("open", "done", "unknown"):
                    item_state = "unknown"
                sn, sq = _basis(row, sources, "state_n", "state_quote")
                if item_state == "done" and sn is None:
                    item_state = "unknown"
                if item_state == "unknown":
                    sn, sq = None, ""
            items.append(Item(kind, text, n, quote, owner, due, item_state, sn, sq))
            count += 1
    return Card(
        sanitize(_str(data.get("summary")), SUMMARY_CHARS),
        state,
        state_n,
        state_quote,
        tuple(lines),
        tuple(items),
        dropped,
    )


def rule_card(members: Sequence[Member]) -> Card | None:
    if len(members) != 1 or len(members[0].body) > LINE_CHARS or members[0].files:
        return None
    m = members[0]
    text = sanitize(m.body, LINE_CHARS)
    return Card(text, "unknown", None, "", (Line(m.n, text, "other"),), (), 0)


def keep_lines(new: Sequence[Line], frozen: Mapping[int, Line]) -> tuple[Line, ...]:
    lines = {line.n: line for line in new} | dict(frozen)
    return tuple(lines[n] for n in sorted(lines))


def fingerprint(members: Sequence[tuple[int, str, Sequence[Mapping[str, Any]]]]) -> str:
    payload = json.dumps([FORMAT, members], ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()
