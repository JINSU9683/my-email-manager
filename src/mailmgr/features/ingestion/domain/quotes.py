"""인용 분리의 텍스트 규칙과 인용 머리 블록 해석(수집 설계 문서 "인용 분리").

HTML 구조 규칙은 `features/ingestion/html.py`에 있다. 여기는 입출력 없는 순수 규칙이다.
"""

from __future__ import annotations

import html
import re
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

# 머리 블록 항목 이름(한국어·영어 Outlook, 국내 그룹웨어, 중국어·일본어 메일 프로그램)
_FIELD = {
    "from": (
        "보낸 사람",
        "보낸사람",
        "보낸이",
        "보낸 이",
        "보내는 사람",
        "발신",
        "발신자",
        "From",
        "Sender",
        "发件人",
        "寄件者",
        "差出人",
    ),
    "sent": (
        "보낸 날짜",
        "보낸날짜",
        "Sent",
        "Date",
        "날짜",
        "날 짜",
        "发送时间",
        "寄件日期",
        "送信日時",
        "日期",
    ),
    "to": (
        "받는 사람",
        "받는사람",
        "받는이",
        "받는 이",
        "수신",
        "수신자",
        "To",
        "Recipient",
        "Recipients",
        "收件人",
        "收件者",
        "宛先",
    ),
    "cc": ("참조", "참 조", "Cc", "CC", "抄送", "副本"),
    "subject": ("제목", "제 목", "메일 제목", "주제", "Subject", "主题", "主旨", "件名"),
    "ignored": (
        "숨은참조",
        "숨은 참조",
        "숨은참조(Bcc)",
        "숨은 참조(Bcc)",
        "Bcc",
        "첨부",
        "첨부파일",
        "Attachments",
        "회신 대상",
        "답장받는 사람",
        "Reply-To",
        "중요도",
        "Importance",
        "Organization",
    ),
}
_FIELD_SUFFIX = {"from": "From", "sent": "Sent|Date", "to": "To", "cc": "Cc", "subject": "Subject"}


def _field_label(key: str, name: str) -> str:
    if key in _FIELD_SUFFIX and "가" <= name[0] <= "힣":
        return re.escape(name) + rf"(?:\s*\((?:{_FIELD_SUFFIX[key]})\))?"
    return re.escape(name)


_FIELD_RE = {
    key: re.compile(
        r"^\s*+\**+\s*+(?:"
        + "|".join(_field_label(key, n) for n in names)
        + r")\s*+\**+\s*+[:：]\**+\s*+(.*)$",
        re.I,
    )
    for key, names in _FIELD.items()
}
# CP949·UTF-8 한글의 첫 바이트는 서유럽 코덱으로 잘못 읽히면 Latin-1 인쇄 문자로 보인다.
# 앞 공백은 소유 수량자로 한 번만 먹는다. 범위 안의 공백(\xa0)은 공백으로 넘기지 않고 바로 시작 글자로 본다
# (예전 식과 맞음·안 맞음이 같다).
_MOJIBAKE_START_RE = re.compile(r"^[^\S\xa0-\xff]*+\**+[^\S\xa0-\xff]*+[\xa0-\xff]")
_MOJIBAKE_CODECS = (("cp1252", "cp949"), ("latin-1", "cp949"), ("cp1252", "utf-8"), ("latin-1", "utf-8"))
# 이름이 깨진 머리 줄: 코드 페이지가 어긋난 본문을 Outlook이 저장하면서 한글을 ?·U+FFFD로 바꾼다
# (2026-12-02 실험). 이름은 못 읽어도 값의 모양(주소·날짜)과 순서로 항목을 정한다.
# 공백은 소유 수량자로 한 번만 먹고 이름은 공백으로 시작·끝나지 않게 한다. 이름 칸이 공백도 받던 예전 식은
# 공백만 긴 줄에서 칸 나누기를 모두 시도해(200칸에 수 분) GIL을 쥔 채 서버 전체를 멈췄다(2026-12-02).
_LOST_LINE_RE = re.compile(
    r"^\s*+\**+\s*+(?P<label>[^:：<>@\d\s](?:[^:：<>@\d]{0,22}?[^:：<>@\d\s])??)\s*+"
    r"(?:\((?P<hint>From|Sent|Date|To|Cc|Bcc|Subject)\))?\s*+\**+\s*+[:：]\**+\s*+(?P<value>.*)$",
    re.I,
)
_LOST_HINTS = {"from": "from", "sent": "sent", "date": "sent", "to": "to", "cc": "cc", "subject": "subject"}
_ADDRESS_IN_RE = re.compile(r"<[^<>@\s]+@[^<>\s]+>|(?<![\w.+-])[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_LOST_DATE_RE = re.compile(
    r"(?<!\d)(\d{4})\D{1,6}?(\d{1,2})\D{1,6}?(\d{1,2})(?!\d)\D{0,16}?(?:(AM|PM)\s*)?"
    r"(\d{1,2}):(\d{2})(?::(\d{2}))?(?:\s*(AM|PM))?",
    re.I,
)
_AMPM_RE = re.compile(r"AM|PM|오전|오후", re.I)
_SEPARATOR_RE = re.compile(
    r"^\s*-{3,}\s*(Original Message|Reply Message|원본 메시지|Forwarded message|전달된 메시지)\s*-{3,}\s*$",
    re.I,
)
# HTML을 Markdown으로 바꾸면 밑줄이 `\_`로 바뀐다.
_UNDERSCORE_SEPARATOR_RE = re.compile(r"^\s*+(?:\\?+_){32,}+\s*+$")

# Gmail 한 줄 머리글: "2026년 8월 3일 (월) 오전 10:00, 이름 <주소>님이 작성:" / "On <날짜> 이름 <주소> wrote:"
# Apple Mail 한국어 "2026. 8. 18. 오전 9:10, 이름 <주소> 작성:", 네이버 "…, 이름님이 작성한 메시지:"
# 그 밖의 국내 프로그램 "…님이 작성하였습니다:", "…님의 말:", 중국어 "在 <날짜>，이름 写道：",
# 일본어 "2026年8月3日(月) 9:12 이름 <주소>:", Thunderbird "On 8/3/2026 9:12 AM, 이름 wrote:"
# 각 모양은 (날짜, 사람) 두 묶음을 돌려준다.
_WROTE_PATTERNS = (
    re.compile(
        r"^\s*((?:\d{4}\s*년\s*\d{1,2}\s*월\s*\d{1,2}\s*일|\d{2,4}[-./]\s*\d{1,2}[-./]\s*\d{1,4}\.?)"
        r"(?:\s*+\S+요일|\s*+[（(]\S{1,3}[)）])?\s*+(?:오전|오후|AM|PM)?\s*+"
        r"(?:\d{1,2}:\d{2}(?::\d{2})?|\d{1,2}\s*+시\s*+\d{1,2}\s*+분(?:\s*+\d{1,2}\s*+초)?)"
        r"(?:\s+(?:AM|PM))?)(?:\s*,\s*|\s+)"
        r"(.+?)\s*+(?:님이|이\(가\)|님의)?\s*+(?:작성(?:하였습니다|했습니다|한 메시지)?|쓰시길|말)"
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
# Lotus Notes 전달: "----- Forwarded by 이름/조직 on 2026-08-03 09:12 -----"
_LOTUS_FORWARD_RE = re.compile(r"^\s*-{3,}\s*Forwarded by\s+(.+?)\s+on\s+(.+?)\s*-{3,}\s*$", re.I)
_FORWARD_LINE_RE = re.compile(r"^\s*(전달된 메일|Begin forwarded message)\s*:\s*$", re.I)
_REPLY_PREFIX_RE = re.compile(r"^\s*((re|fw|fwd|회신|답장|전달)\s*(\[\d+\])?\s*[:：]\s*)+", re.I)
# 이름 뒤 공백은 parse_address가 strip으로 뗀다(`.*?\s*`는 공백이 긴 값에서 제곱 시간이 걸린다).
_ANGLE_ADDR_RE = re.compile(r"^(.*?)<([^<>@\s]+@[^<>\s]+)>\s*$")
_BARE_ADDR_RE = re.compile(r"^[^<>@\s]+@[^<>\s]+$")
_SENDER_TIME = r"(?:0?[1-9]|1[0-2]):\d{2}(?::\d{2})?"
_SENDER_24H_TIME = r"(?:[01]?\d|2[0-3]):\d{2}(?::\d{2})?"
_SENDER_DATE_RE = re.compile(
    rf"(?:\d{{4}}-\d{{2}}-\d{{2}}(?:\s++(?:오전|오후)\s++{_SENDER_TIME}|(?:T|\s++){_SENDER_24H_TIME})"
    rf"|\d{{1,2}}/\d{{1,2}}/\d{{4}},?\s++{_SENDER_TIME}\s++(?:AM|PM))",
    re.I,
)

# 시각: "10:58[:30]" 또는 "10시 58분[ 30초]"(2026-12-02 사용자 요청. 분이 없으면 시각으로 보지 않는다)
_TIME = (
    r"(?:(?P<hh>\d{1,2}):(?P<mm>\d{2})(?::(?P<ss>\d{2}))?"
    r"|(?P<kh>\d{1,2})\s*+시\s*+(?P<km>\d{1,2})\s*+분(?:\s*+(?P<ks>\d{1,2})\s*+초)?)"
)
# 날짜 뒤 공백은 소유 수량자로 읽는다. 공백을 읽는 부분 둘이 붙어 있으면 공백이 긴 줄에서 제곱 시간이 걸렸다
# (2만 칸에 수 초, 2026-12-02). 숫자 날짜와 시각 사이의 요일 등 글자는 40자까지만 건너뛴다.
_KO_DATE_RE = re.compile(
    r"(?P<y>\d{4})\s*[년年]\s*(?P<mo>\d{1,2})\s*[월月]\s*(?P<d>\d{1,2})\s*[일日]"
    r"(?:\s*+\S+요일|\s*+[(（]\S{1,3}[)）])?\s*+(?P<before>오전|오후)?\s*+" + _TIME
)
_ISO_DATE_RE = re.compile(
    r"(?<!\d)(?P<y>\d{4}|\d{2})[-./]\s*(?P<mo>\d{1,2})[-./]\s*(?P<d>\d{1,2})\.?\s*+\D{0,40}?"
    r"(?P<before>오전|오후|AM|PM)?\s*+" + _TIME + r"\s*+(?P<after>AM|PM|오전|오후)?",
    re.I,
)
_MONTHS = {
    name: n
    for n, names in enumerate(
        (
            ("jan", "january"),
            ("feb", "february"),
            ("mar", "march"),
            ("apr", "april"),
            ("may",),
            ("jun", "june"),
            ("jul", "july"),
            ("aug", "august"),
            ("sep", "sept", "september"),
            ("oct", "october"),
            ("nov", "november"),
            ("dec", "december"),
        ),
        1,
    )
    for name in names
}
# 영어 날짜는 형식 목록 대신 구성 요소로 읽는다(2026-12-02: 형식마다 하나씩 더하다 미국식 24시간제가 빠졌다).
# 요일·월 이름·일·네 자리 연도는 순서와 상관없고, 시각(12·24시간제)과 그 뒤 시간대를 따로 찾는다.
_WEEKDAYS = frozenset(
    {
        *("mon", "monday", "tue", "tues", "tuesday", "wed", "weds", "wednesday"),
        *("thu", "thur", "thurs", "thursday", "fri", "friday", "sat", "saturday", "sun", "sunday"),
    }
)
_DATE_FILLERS = frozenset({"at", "on", "the", "of"})
_EN_TIME_RE = re.compile(
    r"(?<![\d:])(\d{1,2}):(\d{2})(?::(\d{2}))?(?![\d:])(?:\s*+([ap])\.?\s?m\b\.?)?", re.I
)
# 시각 바로 뒤의 시간대. 오프셋은 UTC에서 동쪽으로 몇 분인지다.
_TZ_RE = re.compile(
    r"[\s,]*+\(?\s*+(?:(?:GMT|UTC)\s*+(?P<s1>[+-])\s*+(?P<h1>\d{1,2})(?::?(?P<m1>\d{2}))?"
    r"|(?P<s2>[+-])(?P<h2>\d{2}):?(?P<m2>\d{2})(?!\d)|(?P<name>GMT|UTC|Z|KST|JST)(?![A-Za-z]))",
    re.I,
)
_ABSENT_RE = re.compile(r"^\(?(?:없음|none)\)?\.?$", re.I)
_TZ_NAMES = {"gmt": 0, "utc": 0, "z": 0, "kst": 540, "jst": 540}
_DATE_TOKEN_RE = re.compile(r"\d+(?:st|nd|rd|th)?(?![A-Za-z])|[A-Za-z]+|\S", re.I)
# 숫자 날짜: '/'는 미국식 월/일/연, '.'은 유럽식 일.월.연. 연-월-일은 _ISO_DATE_RE가 먼저 읽는다.
_NUM_DATE_RE = re.compile(r"(?<![\d./])(\d{1,2})([/.])(\d{1,2})\2(\d{4})(?![\d./])")


# 모르는 이름 줄: 글자로 시작하는 16자 이하 낱말·공백(영문 괄호 표기 허용) + 콜론 + 100자 이하 값.
_UNKNOWN_RE = re.compile(
    r"^\s*+(?P<label>[^\W\d_](?:[^\W_]|[ ](?=[^\W_])){0,15}+)"
    r"\s*+(?:\([A-Za-z ]{1,20}\))?\s*+[:：]\s*+(?P<value>.*)$"
)
_NOT_LABELS = frozenset(
    {"re", "fw", "fwd", "aw", "sv", "tr", "회신", "답장", "전달", "http", "https", "mailto"}
)
# Markdown 꾸밈: 강조(`**`·`__`)와 백슬래시 이스케이프
_EMPHASIS_RE = re.compile(r"\*\*|__")
_ESCAPE_RE = re.compile(r"\\([\\`*_{}\[\]()<>#+.!|\-])")


@dataclass(frozen=True)
class Label:
    """머리 줄 하나: 항목(from·sent·to·cc·subject·ignored·unknown)과 값.

    `guessed`는 이름이 깨져 값의 모양으로 정한 항목이다.
    """

    key: str
    value: str
    guessed: bool = False


def plain_line(line: str) -> str:
    """머리 줄 읽기 전에 Markdown 꾸밈을 벗긴다(HTML 강조·이스케이프가 남긴 흔적)."""
    return _EMPHASIS_RE.sub("", _ESCAPE_RE.sub(r"\1", line))


def read_label(line: str, seen: Collection[str] = ()) -> Label | None:
    """한 줄이 머리 줄이면 항목과 값. 아는 이름 → 깨진 글자 되돌리기 → 깨진 이름 추정 → 모르는 이름 순서다."""
    text = plain_line(line)
    if (match := _match_field_with_fallback(text)) is not None:
        return Label(match[0], match[1].strip())
    if (lost := _lost_field(text, seen)) is not None:
        return Label(lost[0], lost[1].strip(), guessed=True)
    unknown = _UNKNOWN_RE.match(text)
    if (
        unknown is not None
        and unknown["label"].lower() not in _NOT_LABELS
        and not unknown["value"].startswith("//")
        and len(unknown["value"]) <= 100
    ):
        return Label("unknown", unknown["value"].strip())
    return None


def _unknown_fits(lines: list[str], j: int, limit: int) -> bool:
    """j번째 줄부터 이어진 모르는 이름 줄들이 머리에 들 수 있다: 그 뒤가 빈 줄·끝이거나 아는 머리 줄이다."""
    k = j
    while (
        k < len(lines)
        and k < limit
        and (label := read_label(lines[k])) is not None
        and label.key == "unknown"
    ):
        k += 1
    return k >= len(lines) or not lines[k].strip() or _line_key(lines[k], ()) is not None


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
    # 이름이 깨진 머리에서 오전·오후 표시도 깨져 12시간 뒤(12시는 앞) 시각일 수도 있다
    sent_hour_ambiguous: bool = False
    # 머리에 적힌 시간대(UTC에서 동쪽으로 분). 없으면 PC 시간대로 본다.
    sent_offset: int | None = None
    # 보낸 날짜 값이 "없음"·"None": 원본 메일에 보낸 시각이 원래 없다(대리인이 전달한 회의 일정 등)
    sent_absent: bool = False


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
    """머리에 적힌 현지 시각(시간대 없음)."""
    return parse_datetime(value)[0]


def parse_datetime(value: str) -> tuple[datetime | None, int | None]:
    """(머리에 적힌 현지 시각, 시각 뒤에 적힌 시간대 오프셋 분 또는 None)."""
    try:
        return _parse_date(value.replace("\xa0", " ").strip())
    except ValueError:
        # 날짜 형식은 맞지만 달·일 등이 범위를 벗어나도 인용 전체를 버리지 않는다.
        return None, None


def _parse_date(value: str) -> tuple[datetime | None, int | None]:
    m = _KO_DATE_RE.search(value) or _ISO_DATE_RE.search(value)
    if m:
        y = m["y"]
        year = int(y) + (2000 if len(y) == 2 else 0)
        hh, mm, ss = (m["hh"], m["mm"], m["ss"]) if m["hh"] else (m["kh"], m["km"], m["ks"])
        ampm = m["before"] or m.groupdict().get("after")
        when = datetime(year, int(m["mo"]), int(m["d"]), _hour(int(hh), ampm), int(mm), int(ss or 0))
        return when, _offset_after(value, m.end())[0]
    return _parse_parts(value)


def _parse_parts(value: str) -> tuple[datetime | None, int | None]:
    """영어·숫자 날짜를 구성 요소로 읽는다. 날짜와 상관없는 낱말이 섞이면 읽지 않는다."""
    t = _EN_TIME_RE.search(value)
    if t is None:
        return None, None
    hh, mm, ss, ampm = t.groups()
    hour = _hour(int(hh), f"{ampm}m" if ampm else None)
    offset, end = _offset_after(value, t.end())
    rest = re.sub(r"\([^()]*\)", " ", value[: t.start()] + " " + value[end:])
    numeric = _NUM_DATE_RE.search(rest)
    year = month = day = None
    if numeric:
        a, sep, b, y = numeric.groups()
        first, second = int(a), int(b)
        year = int(y)
        month, day = (second, first) if sep == "." or first > 12 else (first, second)
        rest = rest[: numeric.start()] + " " + rest[numeric.end() :]
    for token in _DATE_TOKEN_RE.findall(rest):
        word = token.lower()
        if word in _WEEKDAYS or word in _DATE_FILLERS or word in {",", ".", "-"}:
            continue
        if word in _MONTHS and month is None:
            month = _MONTHS[word]
        elif token[0].isdigit():
            digits = re.match(r"\d+", token)[0]  # type: ignore[index]
            if len(digits) == 4 and year is None and digits == token:
                year = int(digits)
            elif len(digits) <= 2 and day is None:
                day = int(digits)
            else:
                return None, None
        else:
            return None, None
    if year is None or month is None or day is None:
        return None, None
    return datetime(year, month, day, hour, int(mm), int(ss or 0)), offset


def _offset_after(value: str, position: int) -> tuple[int | None, int]:
    """시각 바로 뒤의 시간대 (오프셋 분, 끝 위치). 없으면 (None, position)."""
    m = _TZ_RE.match(value, position)
    if m is None:
        return None, position
    if m.group("name"):
        minutes = _TZ_NAMES[m.group("name").lower()]
    else:
        sign, hours, mins = (
            (m.group("s1"), m.group("h1"), m.group("m1")) if m.group("s1") else m.group("s2", "h2", "m2")
        )
        if int(hours) > 14 or int(mins or 0) >= 60:
            return None, position
        minutes = (int(hours) * 60 + int(mins or 0)) * (-1 if sign == "-" else 1)
    end = m.end()
    if value[m.start() : end].lstrip(" ,").startswith("(") and value[end : end + 1] == ")":
        end += 1
    return minutes, end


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
    lines = [line for line in text.splitlines() if line.strip()]
    if len(lines) == 1 and _wrote_match(lines[0]):
        return parse_wrote(lines[0])
    fields: dict[str, str] = {}
    lost: set[str] = set()  # 이름이 깨진 줄에서 값의 모양으로 정한 항목
    current: str | None = None
    quoted = text.lstrip().startswith(">")
    for line in text.splitlines():
        if quoted:
            line = re.sub(r"^\s*(?:>\s*)+", "", line)
        if not line.strip():
            current = None
            continue
        label = read_label(line, fields)
        if label is not None:
            current = label.key
            if current in ("ignored", "unknown"):
                current = None  # 무시할 항목·모르는 이름은 경계일 뿐 값을 모으지 않는다
            elif current not in fields:
                fields[current] = _header_value(label.value)
                if label.guessed:
                    lost.add(current)
            else:
                current = None  # 겹친 항목(회의 일정의 "날짜:" 등)과 그 이어진 줄은 앞 값에 붙이지 않는다
        elif current is not None:
            previous, value = fields[current], _header_value(line)
            separator = "" if previous.endswith(("(", "[", "<")) or value.startswith((")", "]", ">")) else " "
            fields[current] = (previous + separator + value).strip()
    name, addr, sender_date, sender_offset = _parse_sender(fields.get("from", ""))
    sent, offset = parse_datetime(fields["sent"]) if "sent" in fields else (None, None)
    ambiguous = False
    if "sent" in lost:
        sent, ambiguous = _lost_date(fields["sent"])
    elif sent is None:
        sent, offset = sender_date, sender_offset
    subject = fields.get("subject")
    if "subject" in lost and subject is not None and _has_lost_chars(subject):
        subject = None  # 깨진 제목은 원본 제목과 맞지 않아 원본 찾기를 막는다
    return QuoteHeader(
        raw=text.strip(),
        sender_name=_drop_lost(name) if "from" in lost else name,
        sender_address=addr,
        sent_local=sent,
        subject=subject,
        to=_people(fields.get("to", ""), lost=("to" in lost)),
        cc=_people(fields.get("cc", ""), lost=("cc" in lost)),
        sent_hour_ambiguous=ambiguous,
        sent_offset=offset if sent is not None else None,
        sent_absent=sent is None and _ABSENT_RE.match(fields.get("sent", "")) is not None,
    )


def _parse_sender(value: str) -> tuple[str | None, str | None, datetime | None, int | None]:
    """그룹웨어 발신 줄 끝의 괄호에서 시각과 시간대를 읽는다."""
    sender, _, suffix = value.rpartition("(")
    if sender and suffix.endswith(")"):
        stamp = suffix[:-1].strip()
        name, address = parse_address(sender)
        if (name or address) and (match := _SENDER_DATE_RE.match(stamp)):
            offset, end = _offset_after(stamp, match.end())
            # 시간대를 생략하면 이미 끝이다. 남은 시간대 글자를 못 읽으면 PC 시간대를 쓰지 않는다.
            if end == len(stamp) and (sent := parse_date(match[0])) is not None:
                return name, address, sent, offset
        if address and re.search(r"\b\d{4}\b", stamp) and _EN_TIME_RE.search(stamp):
            return name, address, None, None
    name, address = parse_address(value)
    return name, address, None, None


def _people(value: str, *, lost: bool) -> tuple[Person, ...]:
    people = parse_people(value)
    return tuple(Person(_drop_lost(p.name), p.address) for p in people) if lost else people


def _has_lost_chars(value: str) -> bool:
    return "�" in value or "??" in value or bool(re.search(r"[\x80-˿]", value))


def _drop_lost(value: str | None) -> str | None:
    return None if value is None or _has_lost_chars(value) else value


def _lost_parts(line: str) -> tuple[str | None, str] | None:
    """이름이 깨진 머리 줄이면 (영문 괄호 표기로 정해진 항목 또는 None, 값). 아니면 None.

    이름은 24자 이하이고 ASCII 영숫자가 없으며 ?, U+FFFD, Latin-1·Latin 확장 글자를 하나 이상 담아야 한다.
    """
    m = _LOST_LINE_RE.match(line)
    if m is None or not m.group("value").strip():
        return None
    label = m.group("label").strip().strip("*").strip()
    if not label or any(c.isascii() and c.isalnum() for c in label):
        return None
    if not any(c in "?�" or 0x80 <= ord(c) <= 0x2FF for c in label):
        return None
    hint = m.group("hint")
    return (_LOST_HINTS.get(hint.lower(), "ignored") if hint else None), m.group("value")


def _lost_field(line: str, seen: Collection[str]) -> tuple[str, str] | None:
    """이름이 깨진 머리 줄의 항목을 값의 모양과 이미 읽은 항목으로 정한다.

    주소는 차례로 보낸 사람·받는 사람·참조, 날짜는 보낸 날짜, 보낸 사람 뒤의 나머지 첫 값은 제목이다.
    """
    parts = _lost_parts(line)
    if parts is None:
        return None
    hint, value = parts
    if hint is not None:
        return hint, value
    if _ADDRESS_IN_RE.search(value):
        key = next((k for k in ("from", "to", "cc") if k not in seen), "ignored")
        return key, value
    if "sent" not in seen and _lost_date(value)[0] is not None:
        return "sent", value
    if "from" in seen and "subject" not in seen:
        return "subject", value
    return None


def _lost_date(value: str) -> tuple[datetime | None, bool]:
    """깨진 머리의 날짜. 등록된 모양이 아니면 네 자리 연도·월·일·시:분을 차례로 찾는다.

    오전·오후 표시가 깨져 1~12시이면 12시간 차이를 알 수 없다고 표시한다.
    """
    parsed = parse_date(value)
    if parsed is None and (m := _LOST_DATE_RE.search(value)):
        y, mo, d, before, hh, mm, ss, after = m.groups()
        ampm = before or after
        try:
            parsed = datetime(int(y), int(mo), int(d), _hour(int(hh), ampm), int(mm), int(ss or 0))
        except ValueError:
            return None, False
    if parsed is None:
        return None, False
    lost_ampm = not _AMPM_RE.search(value) and _has_lost_chars(value)
    return parsed, lost_ampm and 1 <= parsed.hour <= 12


def header_starts(line: str) -> bool:
    """머리 블록의 첫 줄(보낸 사람)일 수 있는 줄. 이름이 깨졌어도 값이 주소이면 그렇다."""
    return _line_key(line, ()) == "from"


def _line_key(line: str, seen: Collection[str]) -> str | None:
    """아는 머리 줄(깨진 이름 추정 포함)의 항목. 모르는 이름 줄과 머리 줄이 아닌 줄은 None."""
    label = read_label(line, seen)
    return label.key if label is not None and label.key != "unknown" else None


def parse_wrote(line: str) -> QuoteHeader:
    """Gmail 한 줄 머리글에서 보낸 사람과 시각을 읽는다. 받는 사람은 이 모양에 없다."""
    m = _wrote_match(line)
    if not m:
        return QuoteHeader(raw=line.strip())
    name, addr = parse_address(_header_value(m.group(2)))
    sent, offset = parse_datetime(m.group(1))
    return QuoteHeader(
        raw=line.strip(), sender_name=name, sender_address=addr, sent_local=sent, sent_offset=offset
    )


def _leading_header(quoted: list[str]) -> tuple[QuoteHeader, list[str]] | None:
    """`>` 인용 맨 앞의 머리 블록을 읽고 나머지 본문을 돌려준다."""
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


def _match_field(line: str) -> tuple[str, str] | None:
    for key, rx in _FIELD_RE.items():
        if match := rx.match(line):
            return key, match.group(1)
    return None


def _match_field_with_fallback(line: str) -> tuple[str, str] | None:
    match = _match_field(line)
    if match is not None or not _MOJIBAKE_START_RE.match(line):
        return match
    for mistaken_codec, correct_codec in _MOJIBAKE_CODECS:
        try:
            recovered = line.encode(mistaken_codec).decode(correct_codec)
        except UnicodeError:
            continue
        if match := _match_field(recovered):
            return match
    return None


def header_field(line: str) -> str | None:
    """이름을 읽을 수 있는 아는 머리 줄의 항목(깨진 이름 추정과 모르는 이름은 빼고)."""
    match = _match_field_with_fallback(plain_line(line))
    return match[0] if match is not None else None


def _ignored_continuation(line: str, following: list[str]) -> bool:
    if line[0:1].isspace():
        return True
    # 들여쓰기가 사라진 줄은 빈 줄 전에 다음 항목이 있을 때만 머리글로 본다.
    for next_line in following:
        if not next_line.strip():
            break
        if header_field(next_line) is not None:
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
    key = _line_key(line, seen)
    if key is None and not re.search("[:：]", line) and j + 1 < len(lines) and lines[j + 1].strip():
        merged = f"{line.rstrip()} {lines[j + 1].lstrip()}"
        if (merged_key := _line_key(merged, seen)) is not None and merged_key not in seen:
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
    seen = {key for line in after if (key := _line_key(line, ())) not in (None, "ignored")}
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
            label = read_label(line)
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


def split_text(text: str, *, bare_gt_quotes: bool = True) -> list[Segment]:
    """텍스트 본문을 새 본문과 인용 조각으로 나눈다. 머리 블록마다 한 조각, `>` 줄 묶음도 한 조각이다.

    인용 조각 안의 인용(한 줄 머리글 뒤 `>` 블록, 그 안의 구분선·머리 블록)도 같은 규칙으로 다시 나눈다.
    `bare_gt_quotes`가 거짓이면(HTML 본문) 한 줄 머리글도 머리 블록도 없는 `>` 줄 묶음은 본문으로 둔다.
    HTML에서는 그런 `>` 줄이 화살표·경로 표시나 들여쓰기용 blockquote일 수 있다.
    머리 없는 인용으로 분리하면 원본을 복원할 수 없고 본문에서 해당 줄만 빠진다.
    """
    return split_nested(_split_flat(text, bare_gt_quotes), bare_gt_quotes=bare_gt_quotes)


def _merge_empty_headers(segments: list[Segment]) -> list[Segment]:
    """본문이 빈 머리 있는 인용 + 바로 뒤 머리 없는 인용은 하나다(본문이 머리글보다 한 겹 깊은 `>`).

    따로 두면 복원 메일 본문이 비고 머리 없는 조각이 파싱 실패로 남는다(2026-11-26 파일럿 e2e).
    본문도 머리도 없는 인용 조각과 회신 구분선만 남은 조각은 버린다.
    """
    out: list[Segment] = []
    for seg in segments:
        raw_header = seg.header.raw if seg.header else ""
        if seg.kind == "quote":
            if not raw_header and not seg.text.strip():
                continue
            if _SEPARATOR_RE.fullmatch(raw_header) and all(
                line.strip() in ("", "---") for line in seg.text.splitlines()
            ):
                continue
        prev = out[-1] if out else None
        if (
            seg.kind == "quote"
            and not raw_header
            and prev is not None
            and prev.kind == "quote"
            and prev.header is not None
            and prev.header.raw
            and not prev.text.strip()
        ):
            out[-1] = Segment("quote", seg.text, prev.header, prev.raw_html or seg.raw_html)
            continue
        out.append(seg)
    return _drop_rules_before_quotes(out)


_RULE_RE = re.compile(r"^\s*+([-*_])(?:\s*+\1){2,}+\s*+$")


def _drop_rules_before_quotes(segments: list[Segment]) -> list[Segment]:
    """인용 바로 앞 조각 끝의 수평선(`<hr>`의 `---` 등)은 경계의 일부다. 떼고 빈 새 본문 조각은 버린다."""
    out: list[Segment] = []
    for k, seg in enumerate(segments):
        if k + 1 < len(segments) and segments[k + 1].kind == "quote":
            lines = seg.text.rstrip().splitlines()
            if lines and _RULE_RE.match(lines[-1]):
                while lines and (not lines[-1].strip() or _RULE_RE.match(lines[-1])):
                    lines.pop()
                seg = Segment(seg.kind, "\n".join(lines), seg.header, seg.raw_html)
                if seg.kind == "new" and not seg.text.strip():
                    continue
        out.append(seg)
    return out


def split_nested(segments: list[Segment], *, bare_gt_quotes: bool = True) -> list[Segment]:
    """인용 조각마다 본문을 다시 나눠 인용의 인용을 따로 꺼낸다(HTML 인용 조각에도 쓴다).

    HTML 인용 조각 안에 글자로 남은 인용이 나뉘지 않아 복원 메일이 모자랐다(2026-11-26 파일럿 e2e).
    """
    out: list[Segment] = []
    for seg in segments:
        while seg.kind == "quote" and (body := _unquote(seg.text)) != seg.text:
            # HTML blockquote 변환처럼 조각 전체가 `>`로 시작하면 그 겹은 이 인용 자신의 표시다.
            # 바깥 blockquote 안의 인용 표시 요소로 자른 조각은 겹이 여럿이다(머리 없는 `>` 묶음을
            # HTML에서 본문으로 두면서 남은 겹이 다시 잘리지 않게 됐다, 2026-12-02).
            seg = Segment("quote", body, seg.header, seg.raw_html)
        if seg.kind == "quote" and not (seg.header and seg.header.raw):
            lines = seg.text.splitlines()
            first = next((n for n, line in enumerate(lines) if line.strip()), None)
            if first is not None and _wrote_match(lines[first]):
                # 머리 없는 인용이 한 줄 머리글로 시작하면 그 줄이 이 인용의 머리다
                rest = "\n".join(lines[first + 1 :]).strip("\n")
                seg = Segment("quote", rest, parse_wrote(lines[first].strip()), seg.raw_html)
        inner = _split_flat(seg.text, bare_gt_quotes) if seg.kind == "quote" else [seg]
        if seg.kind != "quote" or (len(inner) == 1 and inner[0].kind == "new"):
            out.append(seg)
            continue
        lead = inner[0].text if inner[0].kind == "new" else ""
        out.append(Segment("quote", lead, seg.header, seg.raw_html))
        out.extend(
            split_nested(inner[1:] if inner[0].kind == "new" else inner, bare_gt_quotes=bare_gt_quotes)
        )
    return _merge_empty_headers(out)


def attach_wrote_lines(segments: list[Segment]) -> list[Segment]:
    """머리 없는 인용 바로 앞 조각이 한 줄 머리글("…님이 작성:", "On … wrote:")로 끝나면
    그 줄을 인용의 머리로 옮긴다.

    HTML에서는 머리글 줄이 `blockquote` 밖(앞 문단)에 있어 서로 다른 조각으로 갈린다(2026-11-26 파일럿 e2e).
    """
    out: list[Segment] = []
    for seg in segments:
        if out and seg.kind == "quote" and not (seg.header and seg.header.raw):
            lines = out[-1].text.rstrip().splitlines()
            if lines and _wrote_match(lines[-1]):
                prev = out[-1]
                out[-1] = Segment(prev.kind, "\n".join(lines[:-1]).rstrip(), prev.header, prev.raw_html)
                seg = Segment("quote", seg.text, parse_wrote(lines[-1].strip()), seg.raw_html)
        out.append(seg)
    return out


def _unquote(text: str) -> str:
    lines = text.splitlines()
    if not any(line.strip() for line in lines):
        return text
    if not all(line.lstrip().startswith(">") for line in lines if line.strip()):
        return text
    return "\n".join(re.sub(r"^\s*>\s?", "", line) for line in lines)


def _split_flat(text: str, bare_gt_quotes: bool = True) -> list[Segment]:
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
        lotus = _LOTUS_FORWARD_RE.match(line)
        one_line = None if lotus else _wrote_match(line)
        strict = parse_wrote(line.strip()) if one_line else None
        if lotus or (strict and (strict.sender_name or strict.sender_address) and strict.sent_local):
            # 날짜와 보낸 사람을 읽은 한 줄 머리글은 뒤에 '>' 줄이 없어도 인용의 시작이다
            # (HTML이 글자로 풀린 회신 사슬, 2026-11-26 파일럿 e2e). '>' 줄은 인용을 다시 나눌 때 벗긴다.
            flush()
            kind = "quote"
            if lotus:
                sent = parse_date(lotus.group(2))
                header = QuoteHeader(raw=line.strip(), sender_name=lotus.group(1).strip(), sent_local=sent)
            else:
                header = strict
            i += 1
            continue
        separator = _SEPARATOR_RE.match(line)
        if separator or _UNDERSCORE_SEPARATOR_RE.match(line):
            # 구분선과 머리 사이, 머리 항목 사이의 빈 줄은 건너뛴다. 구분선이 따로 문단인 HTML은
            # 글자로 풀면 빈 줄이 생겨 머리를 따로 읽었고, 보낸 사람으로 시작하지 않는 머리는
            # 보낸 시각을 잃었다(2026-12-02).
            block = read_header(lines, i + 1, context="quote")
            if block is not None:
                flush()
                kind = "quote"
                header = parse_header("\n".join(block.lines))
                i = block.end
                continue
            if separator:
                flush()
                kind = "quote"
                header = QuoteHeader(raw=line.strip())
                i += 1
                continue
        block = read_header(lines, i)
        if block is not None:
            flush()
            kind = "quote"
            header = parse_header("\n".join(block.lines))
            i = block.end
            continue
        if kind == "new" and line.lstrip().startswith(">"):
            if not bare_gt_quotes and (bare_end := _bare_gt_block(lines, i, buf)) is not None:
                buf.extend(lines[i:bare_end])  # 머리 없는 `>` 줄 묶음은 화면에 보이는 본문 글이다(HTML)
                i = bare_end
                continue
            # 머리 블록 없는 '>' 인용: 바로 앞의 "... wrote:" 줄을 머리로 쓴다
            while buf and not buf[-1].strip():
                buf.pop()
            wrote = buf.pop() if buf and _wrote_match(buf[-1]) else None
            flush()
            quoted: list[str] = []
            while i < len(lines) and (lines[i].lstrip().startswith(">") or not lines[i].strip()):
                quoted.append(re.sub(r"^\s*>\s?", "", lines[i]))
                i += 1
            leading = None if wrote else _leading_header(quoted)
            if leading is not None:
                quote_header, quoted = leading
            else:
                quote_header = parse_wrote(wrote) if wrote else QuoteHeader(raw="")
            segments.append(Segment("quote", "\n".join(quoted).strip("\n"), quote_header))
            continue
        buf.append(line)
        i += 1
    flush()
    if not segments:
        segments.append(Segment("new", ""))
    return segments


def _bare_gt_block(lines: list[str], i: int, buf: list[str]) -> int | None:
    """i번째 줄부터의 `>` 줄 묶음이 머리 없는 묶음이면 그 끝(다음 줄 번호), 아니면 None.

    바로 앞(빈 줄 건너뜀) 줄이 한 줄 머리글이거나 묶음 맨 앞에 머리 블록이 있으면 머리 있는 인용이다.
    """
    previous = next((line for line in reversed(buf) if line.strip()), None)
    if previous is not None and _wrote_match(previous):
        return None
    end = i
    quoted: list[str] = []
    while end < len(lines) and (lines[end].lstrip().startswith(">") or not lines[end].strip()):
        quoted.append(re.sub(r"^\s*>\s?", "", lines[end]))
        end += 1
    return None if _leading_header(quoted) is not None else end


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
        foreign = (
            len(key) >= 4 and key not in original and header_field(line) is None and _lost_parts(line) is None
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
