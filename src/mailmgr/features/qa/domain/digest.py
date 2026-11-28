"""기간 정리의 첫 문장 원문 고르기와 고르기(리랭크) 응답 읽기. 순수 함수다."""

import json
import re

OPENING_CHARS = 80
_GREETING = re.compile(
    r"^(안녕하세요|안녕하십니까|수고\s*많으십니다|수고하십니다|감사합니다|고맙습니다|dear\b|hi\b|hello\b)",
    re.IGNORECASE,
)
_SELF_INTRO = re.compile(r"입니다\.?$")
_SALUTATION = re.compile(r"^[^,.!?]{1,25}님(?:께)?,\s*")
_SENTENCE_END = re.compile(r"[.!?。](?=\s|$)")


def _skip(line: str) -> bool:
    return (
        not line
        or line.startswith((">", "#", "|", "![", "-- "))
        # 호칭 줄("박지훈 책임님,")은 내용이 아니다.
        or (len(line) <= 30 and line.rstrip(",:").endswith(("님", "님께")))
    )


def _drop_greeting(line: str) -> str:
    """앞의 호칭("박 책임님, ")·인사·짧은 자기소개 문장("안녕하세요.", "표서아입니다.")을 떼어 낸다."""
    line = _SALUTATION.sub("", line, count=1)
    while line:
        end = _SENTENCE_END.search(line)
        first = line[: end.end()] if end else line
        if not (_GREETING.match(first) or (len(first) <= 20 and _SELF_INTRO.search(first))):
            break
        line = line[end.end() :].strip() if end else ""
    return line


def opening_sentence(body: str) -> str | None:
    """새 본문의 첫 내용 문장(원문 그대로의 일부). 인사·호칭·인용 줄은 건너뛴다."""
    for raw in body.splitlines():
        line = _drop_greeting(raw.strip())
        if _skip(line):
            continue
        end = _SENTENCE_END.search(line)
        if end is not None and end.end() <= OPENING_CHARS:
            return line[: end.end()]
        return line[:OPENING_CHARS]
    return None


def parse_rank(text: str, count: int) -> list[int]:
    """`{"threads":[3,1]}`에서 1..count 안의 번호를 처음 나온 순서로 한 번씩."""
    value = json.loads(text)
    if not isinstance(value, dict) or not isinstance(value.get("threads"), list):
        raise ValueError("invalid_rank")
    picked: list[int] = []
    for item in value["threads"]:
        if type(item) is not int:
            raise ValueError("invalid_rank")
        if 1 <= item <= count and item not in picked:
            picked.append(item)
    return picked
