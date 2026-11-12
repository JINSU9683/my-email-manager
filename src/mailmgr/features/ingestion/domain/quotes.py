"""인용 분리의 텍스트 규칙과 인용 머리 블록 해석(수집 설계 문서 "인용 분리").

HTML 구조 규칙은 `features/ingestion/html.py`에 있다. 여기는 입출력 없는 순수 규칙이다.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from datetime import datetime

# 머리 블록 항목 이름(한국어·영어 Outlook)
_FIELD = {
    "from": ("보낸 사람", "보낸사람", "From"),
    "sent": ("보낸 날짜", "보낸날짜", "Sent", "Date", "날짜"),
    "to": ("받는 사람", "받는사람", "To"),
    "cc": ("참조", "Cc", "CC"),
    "subject": ("제목", "Subject"),
}
_FIELD_RE = {
    key: re.compile(
        r"^\s*\**\s*(?:" + "|".join(re.escape(n) for n in names) + r")\s*\**\s*:\**\s*(.*)$", re.I
    )
    for key, names in _FIELD.items()
}
_SEPARATOR_RE = re.compile(
    r"^\s*-{3,}\s*(Original Message|원본 메시지|Forwarded message|전달된 메시지)\s*-{3,}\s*$", re.I
)
_WROTE_RE = re.compile(r"^\s*(On .+ wrote:|.+(님이|이\(가\)) 작성:?)\s*$")
_REPLY_PREFIX_RE = re.compile(r"^\s*((re|fw|fwd|회신|답장|전달)\s*(\[\d+\])?\s*[:：]\s*)+", re.I)
_ANGLE_ADDR_RE = re.compile(r"^(.*?)\s*<([^<>@\s]+@[^<>\s]+)>\s*$")
_BARE_ADDR_RE = re.compile(r"^[^<>@\s]+@[^<>\s]+$")

_KO_DATE_RE = re.compile(
    r"(\d{4})\s*년\s*(\d{1,2})\s*월\s*(\d{1,2})\s*일(?:\s*\S+요일)?\s*(오전|오후)?\s*(\d{1,2}):(\d{2})(?::(\d{2}))?"
)
_ISO_DATE_RE = re.compile(
    r"(\d{4})[-./](\d{1,2})[-./](\d{1,2})\D+?(\d{1,2}):(\d{2})(?::(\d{2}))?\s*(AM|PM|오전|오후)?", re.I
)
_EN_DATE_FORMATS = (
    "%A, %B %d, %Y %I:%M %p",
    "%B %d, %Y %I:%M %p",
    "%a, %d %b %Y %H:%M:%S",
    "%a, %d %b %Y %H:%M",
    "%d %B %Y %H:%M",
    "%A, %d %B %Y %H:%M",
)


@dataclass(frozen=True)
class Person:
    name: str | None
    address: str | None


@dataclass(frozen=True)
class QuoteHeader:
    raw: str
    sender_name: str | None = None
    sender_address: str | None = None
    sent_local: datetime | None = None  # 머리 블록의 시각(현지 시각, 시간대 없음)
    subject: str | None = None
    to: tuple[Person, ...] = ()
    cc: tuple[Person, ...] = ()


@dataclass(frozen=True)
class Segment:
    kind: str  # new | quote
    text: str
    header: QuoteHeader | None = None
    raw_html: str | None = None  # 진단 화면 전용. DB·로그에 추가로 저장하지 않는다.


def normalize_subject(subject: str | None) -> str:
    """비교용 제목: 앞의 RE:/FW:/회신: 등을 떼고 공백을 줄인다."""
    if not subject:
        return ""
    return re.sub(r"\s+", " ", _REPLY_PREFIX_RE.sub("", subject)).strip().lower()


def strip_reply_prefix(subject: str | None) -> str | None:
    """표시용 제목: 앞의 RE:/FW: 등만 뗀다."""
    if subject is None:
        return None
    return _REPLY_PREFIX_RE.sub("", subject).strip() or subject


def is_forward_subject(subject: str | None) -> bool:
    return bool(re.match(r"^\s*(fw|fwd|전달)\s*[:：]", subject or "", re.I))


def parse_address(value: str) -> tuple[str | None, str | None]:
    value = value.strip().strip(";").strip()
    m = _ANGLE_ADDR_RE.match(value)
    if m:
        return (m.group(1).strip().strip('"') or None), m.group(2).lower()
    if _BARE_ADDR_RE.match(value):
        return None, value.lower()
    return (value or None), None


def parse_date(value: str) -> datetime | None:
    try:
        return _parse_date(value)
    except ValueError:
        # 날짜 형식은 맞지만 달·일 등이 범위를 벗어나도 인용 전체를 버리지 않는다.
        return None


def _parse_date(value: str) -> datetime | None:
    value = value.strip()
    m = _KO_DATE_RE.search(value)
    if m:
        y, mo, d, ampm, hh, mm, ss = m.groups()
        return datetime(int(y), int(mo), int(d), _hour(int(hh), ampm), int(mm), int(ss or 0))
    m = _ISO_DATE_RE.search(value)
    if m:
        y, mo, d, hh, mm, ss, ampm = m.groups()
        return datetime(int(y), int(mo), int(d), _hour(int(hh), ampm), int(mm), int(ss or 0))
    for fmt in _EN_DATE_FORMATS:
        try:
            return datetime.strptime(value, fmt)
        except ValueError:
            continue
    return None


def _hour(h: int, ampm: str | None) -> int:
    if ampm is None:
        return h
    pm = ampm.lower() in ("pm", "오후")
    if pm and h < 12:
        return h + 12
    if not pm and h == 12:
        return 0
    return h


def parse_header(text: str) -> QuoteHeader:
    fields: dict[str, str] = {}
    current: str | None = None
    quoted = text.lstrip().startswith(">")
    for line in text.splitlines():
        if quoted:
            line = re.sub(r"^\s*(?:>\s*)+", "", line)
        if not line.strip():
            current = None
            continue
        for key, rx in _FIELD_RE.items():
            m = rx.match(line)
            if m:
                current = key
                fields.setdefault(key, _header_value(m.group(1)))
                break
        else:
            if current is not None:
                previous, value = fields[current], _header_value(line)
                separator = (
                    "" if previous.endswith(("(", "[", "<")) or value.startswith((")", "]", ">")) else " "
                )
                fields[current] = (previous + separator + value).strip()
    name, addr = parse_address(fields["from"]) if "from" in fields else (None, None)
    return QuoteHeader(
        raw=text.strip(),
        sender_name=name,
        sender_address=addr,
        sent_local=parse_date(fields["sent"]) if "sent" in fields else None,
        subject=fields.get("subject"),
        to=parse_people(fields.get("to", "")),
        cc=parse_people(fields.get("cc", "")),
    )


def parse_people(value: str) -> tuple[Person, ...]:
    parts = value.split(";") if ";" in value else re.split(r"(?<=>)\s*,\s*", value)
    return tuple(Person(*parse_address(part)) for part in parts if part.strip())


def missing_fields(header: QuoteHeader | None) -> list[str]:
    if header is None or not header.raw.strip():
        return ["sender", "sent", "to"]
    return [
        key
        for key, missing in (
            ("sender", not (header.sender_name or header.sender_address)),
            ("sent", header.sent_local is None),
            ("to", not header.to),
        )
        if missing
    ]


def _header_value(value: str) -> str:
    return html.unescape(re.sub(r"\\([\\`*_{}\[\]()<>#+.!|\-])", r"\1", value)).strip()


def restored_subject(subject: str | None, parent_subject: str | None) -> str | None:
    """괄호·기호만 남은 머리글은 대화의 표시 제목으로 대체한다."""
    value = _header_value(subject or "")
    return value if sum(c.isalnum() for c in value) >= 2 else strip_reply_prefix(parent_subject)


def header_field(line: str) -> str | None:
    for key, rx in _FIELD_RE.items():
        if rx.match(line):
            return key
    return None


def _header_block_at(lines: list[str], i: int) -> int:
    """i번째 줄에서 머리 블록이 시작하면 블록의 끝(다음 줄 번호)을, 아니면 -1을 돌려준다.

    "보낸 사람:"으로 시작하고 바로 뒤에 날짜·받는 사람·제목 항목이 이어져야 머리 블록이다.
    본문에 "보낸 사람:"이라는 글자만 있는 경우를 걸러 내려는 것이다.
    """
    if header_field(lines[i]) != "from":
        return -1
    j = i + 1
    seen = {"from"}
    current = "from"
    while j < len(lines) and j - i <= 64:
        key = header_field(lines[j])
        if key is None:
            # 제목은 빈 줄 또는 다음 항목까지 이어질 수 있다. 본문과 머리글의 빈 줄은 보존한다.
            if not lines[j].strip() or (current != "subject" and not lines[j][0:1].isspace()):
                break
            j += 1
            continue
        seen.add(key)
        current = key
        j += 1
    if len(seen) >= 3 and ("sent" in seen or "subject" in seen):
        return j
    return -1


def split_text(text: str) -> list[Segment]:
    """텍스트 본문을 새 본문과 인용 조각으로 나눈다. 머리 블록마다 한 조각, `>` 줄 묶음도 한 조각이다."""
    lines = text.splitlines()
    segments: list[Segment] = []
    buf: list[str] = []
    kind = "new"
    header: QuoteHeader | None = None

    def flush() -> None:
        body = "\n".join(buf).strip("\n")
        if body.strip() or kind == "quote":
            segments.append(Segment(kind, body, header))
        buf.clear()

    i = 0
    while i < len(lines):
        line = lines[i]
        if _SEPARATOR_RE.match(line):
            end = _header_block_at(lines, i + 1) if i + 1 < len(lines) else -1
            flush()
            kind = "quote"
            if end > 0:
                header = parse_header("\n".join(lines[i + 1 : end]))
                i = end
            else:
                header = QuoteHeader(raw=line.strip())
                i += 1
            continue
        end = _header_block_at(lines, i)
        if end > 0:
            flush()
            kind = "quote"
            header = parse_header("\n".join(lines[i:end]))
            i = end
            continue
        if kind == "new" and line.lstrip().startswith(">"):
            # 머리 블록 없는 '>' 인용: 바로 앞의 "... wrote:" 줄을 머리로 쓴다
            wrote = buf.pop() if buf and _WROTE_RE.match(buf[-1]) else None
            flush()
            quoted: list[str] = []
            while i < len(lines) and (lines[i].lstrip().startswith(">") or not lines[i].strip()):
                quoted.append(re.sub(r"^\s*>\s?", "", lines[i]))
                i += 1
            segments.append(Segment("quote", "\n".join(quoted).strip("\n"), QuoteHeader(raw=wrote or "")))
            continue
        buf.append(line)
        i += 1
    flush()
    if not segments:
        segments.append(Segment("new", ""))
    return segments


_URL_RE = re.compile(r"""\(?["']?(https?|mailto):[^\s)"']+["']?\)?""", re.I)
_IMAGE_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")


def normalize_line(line: str) -> str:
    """끼워 넣은 답변 판별용 비교 키: 링크 주소·이미지 자리표시자·글머리표·Markdown 기호·공백 차이를 무시한다.

    같은 메일도 원본(예: 순수 RTF)과 인용(예: HTML)에서 글머리표, 링크 표시, 줄 바꿈이 다르게 나온다.
    """
    if line.lstrip().startswith("|"):
        # 원본과 인용의 병합 표현이 달라도 반복된 같은 칸은 같은 내용이다.
        cells = re.split(r"(?<!\\)\|", line.strip().strip("|"))
        keys = [normalize_line(cell) for cell in cells]
        return "".join(k for i, k in enumerate(keys) if i == 0 or k != keys[i - 1])
    line = _IMAGE_RE.sub("", _URL_RE.sub("", line))
    line = re.sub(r"^[\s*_#>]+", "", line)  # 앞쪽 Markdown 기호(굵게 등)를 먼저 뗀다
    line = re.sub(r"^\s*((\d+[.)]|[-*•·])\s+)+", "", line)  # 목록 번호·글머리(두 번 붙은 경우 포함)
    return re.sub(r"[\s*_#>|`\\•·▪◦●○■□※-]+", "", line).lower()


def interleaved_lines(quote_text: str, original_text: str) -> list[tuple[int, int]]:
    """인용 조각에서 원본 새 본문에 없는 줄 묶음의 (시작, 끝) 줄 범위. 끼워 넣은 답변 후보다.

    원본 줄과 하나씩 맞추지 않고, 정규화한 원본 전체 안에 그 줄이 들어 있는지 본다(줄 바꿈 차이 대비).
    """
    original = "".join(normalize_line(x) for x in original_text.splitlines())
    lines = quote_text.splitlines()
    ranges: list[tuple[int, int]] = []
    start: int | None = None
    for i, line in enumerate(lines):
        key = normalize_line(line)
        foreign = len(key) >= 4 and key not in original and header_field(line) is None
        if foreign and start is None:
            start = i
        elif not foreign and key and start is not None:
            ranges.append((start, i))
            start = None
    if start is not None:
        ranges.append((start, len(lines)))
    return ranges


def shingles(text: str, n: int = 4) -> set[str]:
    s = re.sub(r"\s+", "", text)
    return {s[i : i + n] for i in range(max(len(s) - n + 1, 0))}


def similarity(a: str, b: str) -> float:
    """문자 n-gram Jaccard 유사도(머리 블록으로 원본을 못 찾을 때의 보조 수단)."""
    sa, sb = shingles(a), shingles(b)
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / len(sa | sb)
