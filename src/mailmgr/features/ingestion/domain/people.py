"""인용 머리글의 사람 해석기 하나(수집 설계 "4. 인용 분리", 일반화 3단계).

보낸 사람·받는 사람·참조 값을 여기서 읽는다. 보낸 사람 값에서는 그룹웨어 발신 줄 끝 괄호의 시각과 대리 발송
(`대리인 On Behalf Of 담당자`)도 나눈다.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from mailmgr.features.ingestion.domain.when import When, parse_when


@dataclass(frozen=True)
class Person:
    name: str | None
    address: str | None


@dataclass(frozen=True)
class Sender:
    """보낸 사람 값: 실제로 보낸 사람, 대리 발송이면 담당자, 발신 줄 괄호에서 읽은 시각."""

    person: Person
    representing: Person | None = None
    when: When | None = None


_ADDRESS = r"[^<>\[\]@\s]+@[^<>\[\]\s]+"
# 이름 뒤 공백은 strip으로 뗀다(`.*?\s*`는 공백이 긴 값에서 제곱 시간이 걸린다).
# `<주소>`·`<mailto:주소>`·Outlook 평문 회신의 `[mailto:주소]`
_TAIL_ADDR_RE = re.compile(
    rf"^(.*?)(?:<\s*+(?:mailto:)?({_ADDRESS})\s*+>|\[\s*+mailto:({_ADDRESS})\s*+\])\s*$", re.I
)
_BARE_ADDR_RE = re.compile(rf"^{_ADDRESS}$")
_ON_BEHALF_RE = re.compile(r"\s++on\s++behalf\s++of\s++", re.I)
# 발신 줄 괄호가 날짜로 읽히지 않아도 연도와 시각이 보이면 주석이 아니라 깨진 시각으로 본다
_STAMP_HINT_RE = re.compile(r"\b\d{4}\b.*\d{1,2}:\d{2}|\d{1,2}:\d{2}.*\b\d{4}\b")


def parse_person(value: str) -> Person:
    """`이름 <주소>`, `"이름" <주소>`, `이름 [mailto:주소]`, `주소`, 주소 없는 이름."""
    value = value.strip().strip(";").strip()
    m = _TAIL_ADDR_RE.match(value)
    if m:
        name = m.group(1).strip().strip('"').strip() or None
        address = (m.group(2) or m.group(3)).lower()
        return Person(None if name is not None and name.lower() == address else name, address)
    if _BARE_ADDR_RE.match(value):
        return Person(None, value.lower())
    return Person(value or None, None)


_NOTES_PART_RE = re.compile(r"^\s*(?:CN|OU|O|C)\s*=\s*", re.I)


def notes_name(value: str) -> str:
    """Lotus Notes 계층 이름(`이름/조직[/…]`, `CN=이름/O=조직`, 끝의 `@도메인`)에서 사람 이름만 꺼낸다.

    Lotus 전달 줄의 이름은 늘 Notes 이름이라 그 줄에만 쓴다(일반화 7a단계, 2026-12-06).
    """
    first = value.strip().split("@", 1)[0].split("/", 1)[0]
    return _NOTES_PART_RE.sub("", first).strip() or value.strip()


def parse_people(value: str) -> tuple[Person, ...]:
    """여러 사람: `;`로, 없으면 `>`·`]` 뒤의 `,`로 나눈다(`Doe, Jane` 같은 이름 속 쉼표는 나누지 않는다)."""
    parts = value.split(";") if ";" in value else re.split(r"(?<=[>\]])\s*,\s*", value)
    return tuple(parse_person(part) for part in parts if part.strip())


def parse_sender(value: str) -> Sender:
    """보낸 사람 값. 끝 괄호 글 전체가 날짜면 보낸 시각으로 읽는다.

    `On Behalf Of`면 앞을 실제로 보낸 사람, 뒤를 담당자로 나눈다.
    """
    head, when = _split_stamp(value)
    actual, separator, representing = _split_on_behalf(head)
    if not separator:
        return Sender(parse_person(head), None, when)
    return Sender(parse_person(actual), parse_person(representing), when)


def _split_stamp(value: str) -> tuple[str, When | None]:
    sender, _, suffix = value.rpartition("(")
    if not sender or not suffix.rstrip().endswith(")"):
        return value, None
    stamp = suffix.rstrip()[:-1].strip()
    person = parse_person(sender)
    if not (person.name or person.address):
        return value, None
    if (when := parse_when(stamp, whole=True)) is not None:
        return sender, when
    # 연도·시각이 보이는데 읽을 수 없는 괄호(없는 날, 잘못된 시간대): 앞에 적힌 유효한 주소는 지킨다
    if person.address and _STAMP_HINT_RE.search(stamp):
        return sender, None
    return value, None


def _split_on_behalf(value: str) -> tuple[str, str, str]:
    m = _ON_BEHALF_RE.search(value)
    if m is None or not value[: m.start()].strip() or not value[m.end() :].strip():
        return value, "", ""
    return value[: m.start()], m.group(0), value[m.end() :]
