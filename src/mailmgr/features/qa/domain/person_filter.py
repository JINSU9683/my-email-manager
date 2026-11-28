"""목록 조건의 사람 값(sender·recipient·cc)을 읽는다. 순수 함수다.

값은 이름·주소에 든 글자(대소문자 무시)이고, `me`는 내 주소, 앞의 `!`는 "그런 사람이 없음"이다.
완전한 주소(`a@b.c`)는 그 주소와 정확히 같은 사람만이다(`lee@x`가 `suyeon.lee@x`를 고르지 않게).
"""

import re
from dataclasses import dataclass

_FULL_ADDRESS = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


@dataclass(frozen=True)
class PersonFilter:
    text: str  # 소문자로 바꾼 이름·주소 일부. me면 빈 글
    me: bool
    negate: bool
    exact: bool = False  # 완전한 주소면 주소가 같은 사람만


def parse_person(value: str | None) -> PersonFilter | None:
    """빈 값과 `!` 하나는 조건이 아니다."""
    text = (value or "").strip()
    negate = text.startswith("!")
    if negate:
        text = text[1:].strip()
    if not text:
        return None
    if text.casefold() == "me":
        return PersonFilter("", me=True, negate=negate)
    return PersonFilter(text.lower(), me=False, negate=negate, exact=bool(_FULL_ADDRESS.match(text)))
