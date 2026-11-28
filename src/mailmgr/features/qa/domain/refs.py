"""모델에 보이는 번호 표기: 메일 `mail:1096`, 스레드 `thread:475`(DB 번호 그대로).

앞말은 메일 글에 나오지 않아 제목·본문의 부품 코드(EG250A, NR4)와 섞이지 않는다.
설계: docs/design-docs/address-book-design.md "번호 표기".
"""

import re
from dataclasses import dataclass
from typing import Literal

RefKind = Literal["mail", "thread"]
_REF = re.compile(r"(?i)(mail|thread):([1-9]\d*)")
_OLD = re.compile(r"#?([1-9]\d*)")  # 예전 꼴: 숫자 글자, 목록 줄의 #번호


@dataclass(frozen=True)
class Ref:
    kind: RefKind
    id: int


def mail_ref(mail_id: int) -> str:
    return f"mail:{mail_id}"


def thread_ref(thread_id: int) -> str:
    return f"thread:{thread_id}"


def parse_ref(value: object) -> Ref:
    """`mail:N`·`thread:N`을 푼다. 숫자·숫자 글자·`#N`은 메일 번호로 받는다. 다른 값은 ValueError."""
    if isinstance(value, int) and not isinstance(value, bool):
        if value < 1:
            raise ValueError("invalid_ref")
        return Ref("mail", value)
    if not isinstance(value, str):
        raise ValueError("invalid_ref")
    text = value.strip()
    if match := _REF.fullmatch(text):
        kind: RefKind = "mail" if match[1].lower() == "mail" else "thread"
        return Ref(kind, int(match[2]))
    if match := _OLD.fullmatch(text):
        return Ref("mail", int(match[1]))
    raise ValueError("invalid_ref")
