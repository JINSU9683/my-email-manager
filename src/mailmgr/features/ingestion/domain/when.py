"""인용 머리글 날짜 해석기 하나(수집 설계 "4. 인용 분리", 일반화 3단계).

보낸 날짜 항목, 그룹웨어 발신 줄의 괄호, 이름이 깨진 날짜, 한 줄 머리글, Lotus 전달 줄이 모두 여기서 날짜를
읽는다. 결과는 머리에 적힌 현지 시각, 시각 뒤에 적힌 시간대, 그리고 순서가 모호하거나 오전·오후를 잃어
달리 읽을 수 있는 후보 시각이다.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from email.utils import parsedate_tz
from typing import Literal

AlternativeReason = Literal["day_month", "hour_lost", "quoter_tz"]


@dataclass(frozen=True)
class Alternative:
    """달리 읽은 시각. day_month: 일/월 순서를 바꿈, hour_lost: 깨진 머리라 12시간 차이,
    quoter_tz: 머리를 쓴 사람의 알려진 시간대로 읽음(`offset`, 2026-12-06 사용자 결정)."""

    local: datetime
    reason: AlternativeReason
    offset: int | None = None  # 이 후보를 읽을 시간대(UTC에서 동쪽으로 분). 없으면 머리의 시간대를 쓴다


@dataclass(frozen=True)
class When:
    local: datetime  # 머리에 적힌 현지 시각(시간대 없음)
    offset: int | None = None  # 시각 뒤의 시간대(UTC에서 동쪽으로 분). 없으면 PC 시간대로 본다
    alternatives: tuple[Alternative, ...] = ()

    @property
    def order_ambiguous(self) -> bool:
        return any(a.reason == "day_month" for a in self.alternatives)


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
# 월 이름: 영어와 유럽 로캘 Outlook·메일 프로그램(독일어·프랑스어·스페인어, 2026-12-09). 약칭 뒤 마침표는
# 낱말과 따로 건너뛴다. 다른 뜻과 겹치는 낱말(스페인어 화요일 약칭 "mar" 등)은 넣지 않는다.
_MONTH_NAMES = (
    ("jan", "january", "januar", "jänner", "janv", "janvier", "ene", "enero"),
    ("feb", "february", "februar", "févr", "fevr", "février", "fevrier", "febrero"),
    ("mar", "march", "mär", "märz", "maerz", "mars", "marzo"),
    ("apr", "april", "avr", "avril", "abr", "abril"),
    ("may", "mai", "mayo"),
    ("jun", "june", "juni", "juin", "junio"),
    ("jul", "july", "juli", "juil", "juillet", "julio"),
    ("aug", "august", "août", "aout", "ago", "agosto"),
    ("sep", "sept", "september", "septembre", "septiembre", "setiembre"),
    ("oct", "october", "okt", "oktober", "octobre", "octubre"),
    ("nov", "november", "novembre", "noviembre"),
    ("dec", "december", "dez", "dezember", "déc", "décembre", "decembre", "dic", "diciembre"),
)
_MONTHS = {name: n for n, names in enumerate(_MONTH_NAMES, 1) for name in names}
# 영어 날짜는 형식 목록 대신 구성 요소로 읽는다(2026-12-02: 형식마다 하나씩 더하다 미국식 24시간제가 빠졌다).
# 요일·월 이름·일·네 자리 연도는 순서와 상관없고, 시각(12·24시간제)과 그 뒤 시간대를 따로 찾는다.
# 유럽 로캘 날짜("Mittwoch, 22. Oktober 2025 09:25", "mercredi 22 octobre 2025 09:25",
# "miércoles, 22 de octubre de 2025 9:25")도 같은 규칙에 낱말만 더해 읽는다(2026-12-09).
_WEEKDAYS = frozenset(
    {
        *("mon", "monday", "tue", "tues", "tuesday", "wed", "weds", "wednesday"),
        *("thu", "thur", "thurs", "thursday", "fri", "friday", "sat", "saturday", "sun", "sunday"),
        *("montag", "dienstag", "mittwoch", "donnerstag", "freitag", "samstag", "sonnabend", "sonntag"),
        *("mo", "di", "mi", "do", "fr", "sa", "so"),
        *("lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche"),
        *("lun", "mer", "jeu", "ven", "sam", "dim"),
        *("lunes", "martes", "miércoles", "miercoles", "jueves", "viernes", "sábado", "sabado", "domingo"),
    }
)
_DATE_FILLERS = frozenset({"at", "on", "the", "of", "um", "uhr", "le", "à", "de", "del", "el"})
_EN_TIME_RE = re.compile(
    r"(?<![\d:])(\d{1,2}):(\d{2})(?::(\d{2}))?(?![\d:])(?:\s*+([ap])\.?\s?m\b\.?)?", re.I
)
# 회의 일정의 범위 시각: 앞 시각 뒤에 "-"·"~"·"–"로 이어진 둘째 시각(오전·오후 표시 포함)
_RANGE_RE = re.compile(
    r"\s*+[-~–—]\s*+(?:오전|오후|AM|PM)?\s*+\d{1,2}:\d{2}(?::\d{2})?(?![\d:])"
    r"(?:\s*+(?:[ap]\.?\s?m\b\.?|오전|오후))?",
    re.I,
)
# 시각 바로 뒤의 시간대. 오프셋은 UTC에서 동쪽으로 몇 분인지다.
_TZ_RE = re.compile(
    r"[\s,]*+\(?\s*+(?:(?:GMT|UTC)\s*+(?P<s1>[+-])\s*+(?P<h1>\d{1,2})(?::?(?P<m1>\d{2}))?"
    r"|(?P<s2>[+-])(?P<h2>\d{2}):?(?P<m2>\d{2})(?!\d)|(?P<name>GMT|UTC|Z|KST|JST)(?![A-Za-z]))",
    re.I,
)
_TZ_NAMES = {"gmt": 0, "utc": 0, "z": 0, "kst": 540, "jst": 540}
_DATE_TOKEN_RE = re.compile(r"\d+(?:st|nd|rd|th)?(?![A-Za-z])|[^\W\d_]+|\S", re.I)
# 숫자 날짜: '/'는 미국식 월/일/연, '.'은 유럽식 일.월.연. 연-월-일은 _ISO_DATE_RE가 먼저 읽는다.
_NUM_DATE_RE = re.compile(r"(?<![\d./])(\d{1,2})([/.])(\d{1,2})\2(\d{4})(?![\d./])")
# 깨진 머리의 날짜: 등록된 모양이 아니면 네 자리 연도·월·일·시:분을 차례로 찾는다.
_LOST_DATE_RE = re.compile(
    r"(?<!\d)(\d{4})\D{1,6}?(\d{1,2})\D{1,6}?(\d{1,2})(?!\d)\D{0,16}?(?:(AM|PM|오전|오후)\s*)?"
    r"(\d{1,2}):(\d{2})(?::(\d{2}))?(?:\s*(AM|PM))?",
    re.I,
)
_AMPM_RE = re.compile(r"AM|PM|오전|오후", re.I)


def has_lost_chars(value: str) -> bool:
    """저장할 때 깨진 글자(?, U+FFFD, Latin-1·Latin 확장)가 든 값."""
    return "�" in value or "??" in value or bool(re.search(r"[\x80-˿]", value))


def parse_when(value: str, *, lost: bool = False, whole: bool = False) -> When | None:
    """머리 날짜를 읽는다. 못 읽으면 None.

    lost: 이름이 깨진 머리의 값이다. 등록된 모양이 아니어도 연·월·일·시:분을 찾고, 오전·오후 표시가 깨진
    1~12시면 12시간 차 후보를 둔다.
    whole: 글 전체가 날짜여야 한다(그룹웨어 발신 줄 괄호처럼 다른 글과 구별해야 할 때).
    """
    text = value.replace("\xa0", " ").strip()
    found = _safely(_read, text, whole)
    if found is None and lost:
        found = _safely(lambda t, _: _read_lost(t), text, whole)
    if found is None:
        return None
    if lost and not _AMPM_RE.search(text) and has_lost_chars(text) and 1 <= found.local.hour <= 12:
        shifted = found.local + timedelta(hours=12 if found.local.hour < 12 else -12)
        found = When(found.local, found.offset, (*found.alternatives, Alternative(shifted, "hour_lost")))
    return found


def _safely(read: Callable[[str, bool], When | None], text: str, whole: bool) -> When | None:
    try:
        return read(text, whole)
    except ValueError:
        # 날짜 형식은 맞지만 달·일 등이 범위를 벗어나도 인용 전체를 버리지 않는다.
        return None


def _read(text: str, whole: bool) -> When | None:
    m = _KO_DATE_RE.search(text) or _ISO_DATE_RE.search(text)
    if m is None:
        return _read_parts(text)
    y = m["y"]
    year = int(y) + (2000 if len(y) == 2 else 0)
    hh, mm, ss = (m["hh"], m["mm"], m["ss"]) if m["hh"] else (m["kh"], m["km"], m["ks"])
    ampm = m["before"] or m.groupdict().get("after")
    local = datetime(year, int(m["mo"]), int(m["d"]), _hour(int(hh), ampm), int(mm), int(ss or 0))
    offset, end = _offset_after(text, _after_range(text, m.end()))
    if whole and (text[: m.start()].strip(" ,") or text[end:].strip(" .,")):
        return None
    return When(local, offset)


def _read_parts(text: str) -> When | None:
    """영어·숫자 날짜를 구성 요소로 읽는다. 날짜와 상관없는 낱말이 섞이면 읽지 않는다."""
    t = _EN_TIME_RE.search(text)
    if t is None:
        return None
    hh, mm, ss, ampm = t.groups()
    hour = _hour(int(hh), f"{ampm}m" if ampm else None)
    offset, end = _offset_after(text, _after_range(text, t.end()))
    rest = re.sub(r"\([^()]*\)", " ", text[: t.start()] + " " + text[end:])
    numeric = _NUM_DATE_RE.search(rest)
    year = month = day = None
    swapped = False
    if numeric:
        a, sep, b, y = numeric.groups()
        first, second = int(a), int(b)
        year = int(y)
        month, day = (second, first) if sep == "." or first > 12 else (first, second)
        swapped = sep == "/" and first <= 12 and second <= 12 and first != second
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
                return None
        else:
            return None
    if year is None or month is None or day is None:
        return None
    local = datetime(year, month, day, hour, int(mm), int(ss or 0))
    if not swapped:
        return When(local, offset)
    # 두 수가 모두 12 이하인 '/' 날짜: 발신 프로그램이 일/월로 썼을 수도 있다
    return When(local, offset, (Alternative(local.replace(month=day, day=month), "day_month"),))


def _read_lost(text: str) -> When | None:
    m = _LOST_DATE_RE.search(text)
    if m is None:
        return None
    y, mo, d, before, hh, mm, ss, after = m.groups()
    return When(datetime(int(y), int(mo), int(d), _hour(int(hh), before or after), int(mm), int(ss or 0)))


def _after_range(text: str, position: int) -> int:
    """범위 시각이면 둘째 시각 끝, 아니면 position."""
    m = _RANGE_RE.match(text, position)
    return m.end() if m else position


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


_DATE_LINE_RE = re.compile(r"^Date:[ \t]*(.*(?:\r?\n[ \t]+.*)*)", re.I | re.M)


def transport_offset(headers: str | None) -> int | None:
    """전송 헤더 `Date:`의 시간대(UTC에서 동쪽으로 분). 없거나 읽지 못하거나 `-0000`(모름)이면 None.

    인용 머리를 쓴 사람의 메일 프로그램 시간대 근거다
    (2026-12-06 사용자 결정, 수집 설계 "인용한 사람의 시간대 후보").
    """
    match = _DATE_LINE_RE.search(headers or "")
    if match is None:
        return None
    value = " ".join(match.group(1).split())
    parsed = parsedate_tz(value)
    if parsed is None or parsed[9] is None:
        return None
    if parsed[9] == 0 and re.search(r"-0000\b", value):
        return None
    return int(parsed[9]) // 60
