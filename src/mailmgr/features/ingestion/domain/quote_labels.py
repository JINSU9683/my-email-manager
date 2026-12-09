"""인용 머리 항목의 이름과 값 읽기."""

from __future__ import annotations

import re
from collections.abc import Collection
from dataclasses import dataclass

from mailmgr.features.ingestion.domain import quote_lines
from mailmgr.features.ingestion.domain.when import parse_when

# 머리 블록 항목 이름(한국어·영어 Outlook, 국내 그룹웨어, 중국어·일본어 메일 프로그램,
# 독일어·프랑스어·스페인어 로캘 Outlook·메일 프로그램(2026-12-09))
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
        "Von",
        "De",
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
        "Gesendet",
        "Datum",
        "Envoyé",
        "Enviado",
        "Enviado el",
        "Fecha",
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
        "An",
        "À",
        "Para",
    ),
    "cc": ("참조", "참 조", "Cc", "CC", "抄送", "副本", "Kopie"),
    "subject": (
        *("제목", "제 목", "메일 제목", "주제", "Subject", "主题", "主旨", "件名"),
        *("Betreff", "Objet", "Asunto"),
    ),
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
        *("Anlagen", "Wichtigkeit", "Antwort an"),
        "Pièces jointes",
        *("Datos adjuntos", "Importancia"),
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

# 모르는 이름 줄: 글자로 시작하는 16자 이하 낱말·공백(영문 괄호 표기 허용) + 콜론 + 100자 이하 값.
_UNKNOWN_RE = re.compile(
    r"^\s*+(?P<label>[^\W\d_](?:[^\W_]|[ ](?=[^\W_])){0,15}+)"
    r"\s*+(?:\([A-Za-z ]{1,20}\))?\s*+[:：]\s*+(?P<value>.*)$"
)
_NOT_LABELS = frozenset(
    {"re", "fw", "fwd", "aw", "sv", "tr", "회신", "답장", "전달", "http", "https", "mailto"}
)


@dataclass(frozen=True)
class Label:
    """머리 줄 하나: 항목(from·sent·to·cc·subject·ignored·unknown)과 값.

    `guessed`는 이름이 깨져 값의 모양으로 정한 항목이다.
    """

    key: str
    value: str
    guessed: bool = False


def read_label(line: str, seen: Collection[str] = ()) -> Label | None:
    """한 줄이 머리 줄이면 항목과 값. 아는 이름 → 깨진 글자 되돌리기 → 깨진 이름 추정 → 모르는 이름 순서다."""
    text = quote_lines.plain_line(line)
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


def lost_parts(line: str) -> tuple[str | None, str] | None:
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
    parts = lost_parts(line)
    if parts is None:
        return None
    hint, value = parts
    if hint is not None:
        return hint, value
    if _ADDRESS_IN_RE.search(value):
        key = next((k for k in ("from", "to", "cc") if k not in seen), "ignored")
        return key, value
    if "sent" not in seen and parse_when(value, lost=True) is not None:
        return "sent", value
    if "from" in seen and "subject" not in seen:
        return "subject", value
    return None


def header_starts(line: str) -> bool:
    """머리 블록의 첫 줄(보낸 사람)일 수 있는 줄. 이름이 깨졌어도 값이 주소이면 그렇다."""
    return line_key(line, ()) == "from"


def line_key(line: str, seen: Collection[str]) -> str | None:
    """아는 머리 줄(깨진 이름 추정 포함)의 항목. 모르는 이름 줄과 머리 줄이 아닌 줄은 None."""
    label = read_label(line, seen)
    return label.key if label is not None and label.key != "unknown" else None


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
    match = _match_field_with_fallback(quote_lines.plain_line(line))
    return match[0] if match is not None else None
