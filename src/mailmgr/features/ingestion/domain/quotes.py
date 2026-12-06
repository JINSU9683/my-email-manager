"""인용 머리 블록 읽기와 원본 찾기용 비교 규칙.

글자 경계는 `domain/quote_boundary.py`에서 판정하고, HTML 구조는 `features/ingestion/html.py`에서 다룬다.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Literal

from mailmgr.features.ingestion.domain import quote_labels, quote_lines
from mailmgr.features.ingestion.domain.people import (
    Person as _Person,
)
from mailmgr.features.ingestion.domain.people import (
    parse_people as _parse_people,
)
from mailmgr.features.ingestion.domain.people import (
    parse_person,
    parse_sender,
)
from mailmgr.features.ingestion.domain.signatures import signature_of
from mailmgr.features.ingestion.domain.when import Alternative, When, has_lost_chars, parse_when

# Gmail 한 줄 머리글: "2026년 8월 3일 (월) 오전 10:00, 이름 <주소>님이 작성:" / "On <날짜> 이름 <주소> wrote:"
# Apple Mail 한국어 "2026. 8. 18. 오전 9:10, 이름 <주소> 작성:"·"2026. 8. 5. 오전 10:00에 이름 이(가) 쓴 글:",
# 네이버 "…, 이름님이 작성한 메시지:"
# 그 밖의 국내 프로그램 "…님이 작성하였습니다:", "…님의 말:", 중국어 "在 <날짜>，이름 写道：",
# 일본어 "2026年8月3日(月) 9:12 이름 <주소>:", Thunderbird "On 8/3/2026 9:12 AM, 이름 wrote:"
# 각 모양은 (날짜, 사람) 두 묶음을 돌려준다.
_WROTE_PATTERNS = (
    re.compile(
        r"^\s*((?:\d{4}\s*년\s*\d{1,2}\s*월\s*\d{1,2}\s*일|\d{2,4}[-./]\s*\d{1,2}[-./]\s*\d{1,4}\.?)"
        r"(?:\s*+\S+요일|\s*+[（(]\S{1,3}[)）])?\s*+(?:오전|오후|AM|PM)?\s*+"
        r"(?:\d{1,2}:\d{2}(?::\d{2})?|\d{1,2}\s*+시\s*+\d{1,2}\s*+분(?:\s*+\d{1,2}\s*+초)?)"
        r"(?:\s+(?:AM|PM))?)(?:\s*,\s*|에?\s+)"
        r"(.+?)\s*+(?:님이|이\(가\)|님의)?\s*+(?:작성(?:하였습니다|했습니다|한 메시지)?|쓰시길|쓴\s*글|말)"
        r"\s*[:：]?\s*$",
        re.I,
    ),
    re.compile(r"^\s*On\s+(.+?\d:\d{2}(?::\d{2})?(?:\s*[AP]M)?)\s*,?\s+(.+?)\s+wrote:\s*$"),
    re.compile(r"^\s*在\s*(.+?\d:\d{2}(?::\d{2})?)\s*[，,]\s*(.+?)\s*写道\s*[：:]\s*$"),
    re.compile(r"^\s*(\d{4}\s*年.+?\d:\d{2}(?::\d{2})?)\s+(.+?<[^<>@\s]+@[^<>\s]+>)\s*[：:]\s*$"),
)


def _wrote_match(line: str) -> re.Match[str] | None:
    return next((m for rx in _WROTE_PATTERNS if (m := rx.match(line))), None)


# Apple Mail·Gmail 전달 머리: 이 줄 뒤에 "보낸 사람:" 머리 블록이 온다
_FORWARD_LINE_RE = re.compile(r"^\s*(전달된 메일|Begin forwarded message)\s*:\s*$", re.I)
_REPLY_PREFIX_RE = re.compile(r"^\s*((re|fw|fwd|회신|답장|전달)\s*(\[\d+\])?\s*[:：]\s*)+", re.I)
_ABSENT_RE = re.compile(r"^\(?(?:없음|none)\)?\.?$", re.I)


def _unknown_fits(lines: list[str], j: int, limit: int) -> bool:
    """j번째 줄부터 이어진 모르는 이름 줄들이 머리에 들 수 있다: 그 뒤가 빈 줄·끝이거나 아는 머리 줄이다."""
    k = j
    while (
        k < len(lines)
        and k < limit
        and (label := quote_labels.read_label(lines[k])) is not None
        and label.key == "unknown"
    ):
        k += 1
    return k >= len(lines) or not lines[k].strip() or quote_labels.line_key(lines[k], ()) is not None


@dataclass(frozen=True)
class QuoteHeader:
    raw: str
    sender_name: str | None = None
    sender_address: str | None = None
    sent_local: datetime | None = None  # 머리 블록의 시각(현지 시각, 시간대 없음)
    subject: str | None = None
    to: tuple[_Person, ...] = ()
    cc: tuple[_Person, ...] = ()
    # 달리 읽을 수 있는 보낸 시각: 일/월 순서를 바꾼 시각(day_month), 깨진 머리라 12시간 차(hour_lost)
    sent_alternatives: tuple[Alternative, ...] = ()
    # 머리에 적힌 시간대(UTC에서 동쪽으로 분). 없으면 PC 시간대로 본다.
    sent_offset: int | None = None
    # 원본에 없는 항목(sent·to·cc·subject): 값이 "없음"·"None"이거나(대리인이 전달한 회의 일정 등),
    # 보낸 사람을 읽은 이름 붙은 머리 블록에 그 줄이 없거나, 한 줄 머리글이라 원래 없는 항목.
    # 인용 본문을 본 최종 판정은 `domain/header_status.py`가 한다.
    absent: tuple[str, ...] = ()
    garbled: tuple[str, ...] = ()  # 깨진 이름·글자라 값을 버린 항목
    # 대리 발송(`대리인 On Behalf Of 담당자`)의 담당자. 보낸 사람 이름·주소는 실제로 보낸 대리인이다.
    sender_representing: _Person | None = None

    @property
    def sent_absent(self) -> bool:
        return "sent" in self.absent


@dataclass(frozen=True)
class Segment:
    kind: str  # new | quote
    text: str
    header: QuoteHeader | None = None
    raw_html: str | None = None  # 진단 화면 전용. DB·로그에 추가로 저장하지 않는다.
    # 원본에도 머리가 없는 인용(서명 경계의 머리 없는 인용).
    # 파싱 실패가 아니라 원본에 없음으로 센다(2026-12-06 사용자 결정).
    header_absent: bool = False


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


def parse_date(value: str) -> datetime | None:
    """머리에 적힌 현지 시각(시간대 없음)."""
    when = parse_when(value)
    return when.local if when else None


def parse_datetime(value: str) -> tuple[datetime | None, int | None]:
    """(머리에 적힌 현지 시각, 시각 뒤에 적힌 시간대 오프셋 분 또는 None)."""
    when = parse_when(value)
    return (when.local, when.offset) if when else (None, None)


def _with_sent(header: QuoteHeader, when: When | None) -> QuoteHeader:
    """머리에 날짜 해석기가 읽은 보낸 시각(현지 시각·시간대·다른 후보)을 넣는다."""
    if when is None:
        return header
    return replace(
        header, sent_local=when.local, sent_offset=when.offset, sent_alternatives=when.alternatives
    )


def parse_header(text: str) -> QuoteHeader:
    lines = [line for line in text.splitlines() if line.strip()]
    if len(lines) == 1 and _wrote_match(lines[0]):
        return parse_wrote(lines[0])
    fields: dict[str, str] = {}
    lost: set[str] = set()  # 이름이 깨진 줄에서 값의 모양으로 정한 항목
    current: str | None = None
    unknown = False  # 모르는 이름 줄: 빠진 항목이 그 줄에 숨어 있을 수 있다
    quoted = text.lstrip().startswith(">")
    for line in text.splitlines():
        if quoted:
            line = re.sub(r"^\s*(?:>\s*)+", "", line)
        if not line.strip():
            current = None
            continue
        label = quote_labels.read_label(line, fields)
        if label is not None:
            current = label.key
            unknown = unknown or current == "unknown"
            if current in ("ignored", "unknown"):
                current = None  # 무시할 항목·모르는 이름은 경계일 뿐 값을 모으지 않는다
            elif current not in fields:
                fields[current] = quote_lines.header_value(label.value)
                if label.guessed:
                    lost.add(current)
            else:
                current = None  # 겹친 항목(회의 일정의 "날짜:" 등)과 그 이어진 줄은 앞 값에 붙이지 않는다
        elif current is not None:
            previous, value = fields[current], quote_lines.header_value(line)
            separator = "" if previous.endswith(("(", "[", "<")) or value.startswith((")", "]", ">")) else " "
            fields[current] = (previous + separator + value).strip()
    sender = parse_sender(fields.get("from", ""))
    when = parse_when(fields["sent"], lost="sent" in lost) if "sent" in fields else None
    if when is None and "sent" not in lost:
        when = sender.when  # 보낸 날짜 항목을 읽지 못하면 발신 줄 괄호의 시각
    subject = fields.get("subject")
    if "subject" in lost and subject is not None and has_lost_chars(subject):
        subject = None  # 깨진 제목은 원본 제목과 맞지 않아 원본 찾기를 막는다
    name = sender.person.name
    header = QuoteHeader(
        raw=text.strip(),
        sender_name=_drop_lost(name) if "from" in lost else name,
        sender_address=sender.person.address,
        subject=subject,
        to=_people(fields.get("to", ""), lost=("to" in lost)),
        cc=_people(fields.get("cc", ""), lost=("cc" in lost)),
        sender_representing=sender.representing,
    )
    header = _with_sent(header, when)
    complete = "from" in fields and not unknown and not lost and bool(name or sender.person.address)
    values = {"sent": header.sent_local, "to": header.to, "cc": header.cc, "subject": header.subject}
    absent = tuple(
        key
        for key, value in values.items()
        if not value and (_ABSENT_RE.match(fields[key]) is not None if key in fields else complete)
    )
    garbled = tuple(key for key in ("from", *values) if key in lost and not values.get(key, name))
    return replace(header, absent=absent, garbled=garbled)


def _people(value: str, *, lost: bool) -> tuple[_Person, ...]:
    people = _parse_people(value)
    return tuple(_Person(_drop_lost(p.name), p.address) for p in people) if lost else people


def _drop_lost(value: str | None) -> str | None:
    return None if value is None or has_lost_chars(value) else value


def parse_wrote(line: str) -> QuoteHeader:
    """Gmail 한 줄 머리글에서 보낸 사람과 시각을 읽는다. 받는 사람은 이 모양에 없다."""
    m = _wrote_match(line)
    if not m:
        return QuoteHeader(raw=line.strip())
    person = parse_person(quote_lines.header_value(m.group(2)))
    header = QuoteHeader(
        raw=line.strip(),
        sender_name=person.name,
        sender_address=person.address,
        absent=("to", "cc", "subject"),  # 한 줄 머리글에는 받는 사람·참조·제목이 원래 없다
    )
    return _with_sent(header, parse_when(m.group(1)))


def _leading_header(quoted: list[str]) -> tuple[QuoteHeader, list[str]] | None:
    """`>` 인용 맨 앞의 머리 블록이나 한 줄 머리글을 읽고 나머지 본문을 돌려준다.

    한 줄 머리글은 날짜와 보낸 사람을 모두 읽은 것만 쓴다. Apple Mail은 겹친 인용 안 맨 앞에 한 줄 머리글을
    둔다(일반화 7b단계, 2026-12-06).
    """
    first = next((n for n, line in enumerate(quoted) if line.strip()), None)
    if first is not None and _wrote_match(quoted[first]):
        wrote = parse_wrote(quoted[first].strip())
        if (wrote.sender_name or wrote.sender_address) and wrote.sent_local:
            return wrote, quoted[first + 1 :]
    block = read_header(quoted, 0, context="quote")
    if block is None:
        return None
    return parse_header("\n".join(block.lines)), quoted[block.end :]


def leading_header(text: str) -> tuple[QuoteHeader, str] | None:
    """머리 없는 인용 본문(HTML `blockquote` 변환 결과 등)의 맨 앞 머리 블록을 읽는다.

    줄마다 `>`가 붙어 있으면 한 겹 벗겨 읽는다. 머리 블록이 없으면 None.
    """
    lines = text.splitlines()
    if lines and all(line.lstrip().startswith(">") for line in lines if line.strip()):
        lines = [re.sub(r"^\s*>\s?", "", line) for line in lines]
    found = _leading_header(lines)
    if found is None:
        return None
    header, rest = found
    return header, "\n".join(rest).strip("\n")


def continue_header(header: QuoteHeader, text: str) -> tuple[QuoteHeader, str] | None:
    """HTML 인용 표시 요소에서 읽은 머리 바로 뒤(인용 본문 맨 앞)에 이어진 머리 항목 줄까지 한 머리로 읽는다.

    표시 요소(위쪽 테두리 div, divRplyFwdMsg)가 "보낸 사람" 줄만 감싸고 보낸 날짜·받는 사람 줄은 그 뒤 형제
    요소에 있으면 머리에는 보낸 사람만 남는다. 나머지 줄이 인용 본문으로 들어가면 원본을 찾을 수 없다.
    머리에 아직 없던 항목 줄만 잇고, 합친 결과가 머리 블록 조건을 채울 때만 쓴다. 고칠 것이 없으면 None.
    """
    head = [line for line in header.raw.splitlines() if line.strip()]
    lines = text.splitlines()
    block = read_header(lines, 0, context="continue", after=head)
    if block is None:
        return None
    return parse_header("\n".join([*head, *block.lines])), "\n".join(lines[block.end :]).strip("\n")


def same_sender(header: QuoteHeader, name: str | None, address: str | None) -> bool:
    """머리의 보낸 사람이 이 이름·주소의 사람인가. 주소가 둘 다 있으면 주소로, 아니면 이름으로 본다.

    이름은 공백을 빼고 한쪽이 다른 쪽에 들어 있으면 같다고 본다(`김서연 책임매니저 (품질보증팀)`과 `김서연`).
    """
    mine, theirs = (header.sender_address or "").casefold(), (address or "").casefold()
    if mine and theirs:
        return mine == theirs
    a = re.sub(r"\s+", "", header.sender_name or "").casefold()
    b = re.sub(r"\s+", "", name or "").casefold()
    return bool(a and b) and (a in b or b in a)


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


def restored_subject(subject: str | None, parent_subject: str | None) -> str | None:
    """괄호·기호만 남은 머리글은 대화의 표시 제목으로 대체한다."""
    value = quote_lines.header_value(subject or "")
    return value if sum(c.isalnum() for c in value) >= 2 else strip_reply_prefix(parent_subject)


def _ignored_continuation(line: str, following: list[str]) -> bool:
    if line[0:1].isspace():
        return True
    # 들여쓰기가 사라진 줄은 빈 줄 전에 다음 항목이 있을 때만 머리글로 본다.
    for next_line in following:
        if not next_line.strip():
            break
        if quote_labels.header_field(next_line) is not None:
            return True
    return False


HeaderContext = Literal["start", "quote", "continue"]
# 머리 블록이 걸칠 수 있는 줄 수. 받는 사람 목록이 긴 머리와 항목마다 빈 줄이 낀 머리를 담는다.
_HEADER_SPAN = 128


@dataclass(frozen=True)
class HeaderBlock:
    """찾은 머리 블록.

    `lines`는 빈 줄을 뺀 머리 줄(끊긴 항목 이름은 한 줄로 합침), `start`·`end`는 첫 줄과 다음 줄 번호,
    `keys`는 읽은 항목(이어 읽은 경우 앞 머리의 항목 포함)이다.
    """

    lines: tuple[str, ...]
    start: int
    end: int
    keys: frozenset[str]


def is_header_keys(keys: Collection[str]) -> bool:
    """머리 블록 조건: 보낸 사람을 포함한 세 항목 이상이고 보낸 날짜나 제목이 있다."""
    return "from" in keys and len(keys) >= 3 and ("sent" in keys or "subject" in keys)


def _key_at(lines: list[str], j: int, seen: Collection[str]) -> tuple[str | None, str, int]:
    """j번째 줄의 항목, 머리 줄 글자, 쓴 줄 수.

    콜론 없는 줄과 다음 줄을 공백으로 이어 아직 없는 항목 이름이 되면("받는" + "사람: …") 한 줄로 본다.
    원문 줄바꿈이 항목 이름 안에 남은 HTML(2026-12-02)을 모든 경로에서 같게 읽는다.
    """
    line = lines[j]
    key = quote_labels.line_key(line, seen)
    if key is None and not re.search("[:：]", line) and j + 1 < len(lines) and lines[j + 1].strip():
        merged = f"{line.rstrip()} {lines[j + 1].lstrip()}"
        if (merged_key := quote_labels.line_key(merged, seen)) is not None and merged_key not in seen:
            return merged_key, merged, 2
    return key, line, 1


def _continues(current: str, lines: list[str], j: int, limit: int) -> bool:
    """항목 이름이 없는 줄이 앞 항목 값의 이어진 줄인가.

    제목은 다음 항목이나 빈 줄까지 이어지고, 다른 항목은 들여쓴 줄만 잇는다. 무시할 항목·겹친 항목·모르는
    이름은 들여쓴 줄이나 빈 줄 전에 다음 항목이 오는 줄만 받는다(값은 버린다).
    """
    line = lines[j]
    if current == "ignored":
        return _ignored_continuation(line, lines[j + 1 : limit])
    return current == "subject" or line[0:1].isspace()


def read_header(
    lines: list[str], start: int, *, context: HeaderContext = "start", after: Iterable[str] = ()
) -> HeaderBlock | None:
    """start번째 줄에서 머리 블록을 찾는다. 머리 블록을 찾는 곳은 이 함수 하나다(2026-12-05 일반화 2단계).

    - 시작: 아는 항목 줄(무시할 항목·모르는 이름은 시작이 못 된다).
    - 이어진 줄: `_continues`. 겹친 항목은 처음 값을 쓰고 그 줄과 이어진 줄은 경계로만 받는다.
    - 모르는 이름 줄: 빈 줄 없이 머리에 붙어 있고 뒤가 빈 줄·끝·아는 머리 줄일 때 경계로 받는다.
    - 빈 줄: `start`(근거 없는 자리)에서는 끝이다. `quote`(구분선·인용 표시·`>` 인용 뒤)와 `continue`(표시
      요소에서 읽은 머리 뒤)에서는 빈 줄 뒤가 아는 항목 줄이면 계속한다. HTML은 항목 문단마다 빈 줄을 넣는다.
    - `quote`는 맨 앞의 빈 줄과 "전달된 메일:" 줄을 건너뛰고, `continue`는 맨 앞의 빈 줄만 건너뛴다.
    - `continue`는 `after`(앞 머리 줄)에 없던 항목만 잇고, 이미 있는 항목이 나오면 끝이다.
    - 조건(`is_header_keys`)은 앞 머리와 합친 항목으로 본다.
    """
    seen = {key for line in after if (key := quote_labels.line_key(line, ())) not in (None, "ignored")}
    spaced = context != "start"
    j = start
    while (
        spaced
        and j < len(lines)
        and (not lines[j].strip() or (context == "quote" and _FORWARD_LINE_RE.match(lines[j])))
    ):
        j += 1
    first = j
    limit = min(len(lines), first + _HEADER_SPAN)
    taken: list[str] = []
    current: str | None = None  # 이어진 줄을 받을 항목. 빈 줄 뒤에는 None
    end = first
    while j < limit:
        line = lines[j]
        if not line.strip():
            if not spaced or not taken:
                break
            ahead = next((n for n in range(j, limit) if lines[n].strip()), None)
            if ahead is None or _key_at(lines, ahead, seen)[0] is None:
                break
            j, current = ahead, None
            continue
        key, text, step = _key_at(lines, j, seen)
        if key is None:
            label = quote_labels.read_label(line)
            if not taken or current is None:
                break
            if label is not None and label.key == "unknown" and _unknown_fits(lines, j, limit):
                current = "ignored"
            elif not _continues(current, lines, j, limit):
                break
        elif not taken and key == "ignored" and context != "continue":
            break
        elif key in seen:
            if context == "continue":
                break
            current = "ignored"  # 겹친 항목(회의 일정의 "날짜:" 등)
        else:
            current = key
            if key != "ignored":
                seen.add(key)
        taken.append(text)
        j += step
        end = j
    if not taken or not is_header_keys(seen):
        return None
    return HeaderBlock(tuple(taken), first, end, frozenset(seen))


def _signature_start(text: str, anchors: tuple[str, ...]) -> int:
    """조각 끝 서명 블록이 시작하는 줄 번호. 서명이 없으면 줄 수."""
    lines = text.splitlines()
    sig = signature_of(text, anchors)
    if not sig:
        return len(lines)
    flat = text.replace("\r\n", "\n")
    at = flat.rfind(sig)
    return flat.count("\n", 0, at) if at >= 0 else len(lines)


def interleaved_lines(
    quote_text: str, original_text: str, anchors: tuple[str, ...] = ()
) -> list[tuple[int, int]]:
    """인용 조각에서 원본 새 본문에 없는 줄 묶음의 (시작, 끝) 줄 범위. 끼워 넣은 답변 후보다.

    원본 줄과 하나씩 맞추지 않고, 정규화한 원본 전체 안에 그 줄이 들어 있는지 본다(줄 바꿈 차이 대비).
    조각 끝 서명 블록 안의 줄은 보지 않는다. 같은 사람의 서명도 원본과 인용 사본에서 모양(글·표)과 줄이
    다르다(일반화 8b단계, 2026-12-06).
    """
    original = "".join(quote_lines.normalize_line(x) for x in original_text.splitlines())
    lines = quote_text.splitlines()
    signature_from = _signature_start(quote_text, anchors)
    ranges: list[tuple[int, int]] = []
    start: int | None = None
    for i, line in enumerate(lines):
        key = quote_lines.normalize_line(line)
        foreign = (
            i < signature_from
            and len(key) >= 4
            and key not in original
            and quote_labels.header_field(line) is None
            and quote_labels.lost_parts(line) is None
        )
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


def header_writers(sender: str | None, segments: list[Segment]) -> list[str | None]:
    """조각마다 그 인용 머리를 쓴 사람의 주소(소문자). 새 본문 조각은 None.

    첫 인용 머리는 메일의 보낸 사람이, 그 뒤 인용 머리는 바로 바깥 인용 머리의 보낸 사람이 쓴 것으로 본다
    (인용한 사람의 시간대 후보, 2026-12-06 사용자 결정). 바깥 머리에 주소가 없으면 모른다(None).
    """
    writer = sender.casefold() if sender else None
    out: list[str | None] = []
    for seg in segments:
        if seg.kind != "quote":
            out.append(None)
            continue
        out.append(writer)
        address = seg.header.sender_address if seg.header is not None else None
        writer = address.casefold() if address else None
    return out


def written_offsets(sender: str | None, segments: list[Segment]) -> dict[str, set[int]]:
    """사람(주소)마다 그 사람이 쓴 인용 머리에 적힌 시간대(UTC에서 동쪽으로 분)."""
    out: dict[str, set[int]] = {}
    for seg, writer in zip(segments, header_writers(sender, segments), strict=True):
        if writer and seg.header is not None and seg.header.sent_offset is not None:
            out.setdefault(writer, set()).add(seg.header.sent_offset)
    return out
