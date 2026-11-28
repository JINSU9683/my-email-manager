"""사람 찾기의 서명 줄 정리와 순위. 저장소를 모르는 순수 함수다."""

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass


@dataclass(frozen=True)
class PersonRecord:
    """메일에 나온 한 주소. 서명은 그 주소가 보낸 메일의 서명 블록(원문, 최근 것 먼저, 같은 글은 한 번)."""

    address: str
    names: tuple[str, ...]
    sent: int
    received: int  # 받는 사람·참조로 나온 메일 수
    first: str | None  # 보낸 메일의 처음·마지막 시각
    last: str | None
    signatures: tuple[tuple[str, str | None, int], ...] = ()  # (서명, 마지막 쓴 시각, 그 메일 번호)


_PHONE = re.compile(r"\d{2,4}-\d{3,4}-\d{4}")
# 서명 블록에 섞여 들어온 맺음 문장(…니다., …요.)과 인사·안내 문구.
_SENTENCE = re.compile(r"(니다|세요|어요|해요)[.!?]?$|[다요][.!?]$")
_NOT_SIGNATURE = ("감사", "this message", "www.", "http")
SIGNATURE_LINE_CHARS = 60
_MARKUP = re.compile(r"[*_`#>]+")
SIGNATURE_CHARS = 120


def signature_lines(signature: str, names: Sequence[str]) -> str:
    """서명에서 부서·직함·기관 줄만 남긴다. 이미지·전화·주소 줄, `--`, 이름과 '드림'은 뺀다."""
    kept: list[str] = []
    for raw in signature.splitlines():
        line = raw.strip()
        if not line or line.startswith("![") or "@" in line or _PHONE.search(line) or set(line) <= {"-", " "}:
            continue
        line = _MARKUP.sub("", line)
        lowered = line.casefold()
        if (
            len(line) > SIGNATURE_LINE_CHARS
            or _SENTENCE.search(line)
            or any(w in lowered for w in _NOT_SIGNATURE)
        ):
            continue
        # 이름은 낱말 그대로일 때만 뺀다(한 글자 이름이 다른 낱말을 깎지 않게).
        drop = {name for name in names if name} | {"드림"}
        line = " ".join(word for word in line.split() if word not in drop)
        if line and line not in kept:
            kept.append(line)
    return " / ".join(kept)[:SIGNATURE_CHARS]


def signature_variants(
    signatures: Iterable[tuple[str, str | None, int]], names: Sequence[str]
) -> list[tuple[str, str | None, int]]:
    """정리한 뒤 같은 서명은 한 번만, 최근 것 먼저."""
    seen: dict[str, tuple[str, str | None, int]] = {}
    for raw, date, mail_id in signatures:
        line = signature_lines(raw, names)
        if line and line not in seen:
            seen[line] = (line, date, mail_id)
    return list(seen.values())


def _score(person: PersonRecord, tokens: Sequence[str]) -> int:
    names = " ".join(person.names).casefold()
    signatures = " ".join(s[0] for s in person.signatures).casefold()
    address = person.address.casefold()
    total = 0
    for token in tokens:
        total += 3 if token in names else 2 if token in signatures else 1 if token in address else 0
    return total


def query_tokens(query: str) -> list[str]:
    return list(dict.fromkeys(query.casefold().split()))


def rank_people(people: Iterable[PersonRecord], query: str) -> list[PersonRecord]:
    """낱말마다 이름 3·서명 2·주소 1점(가장 큰 값)을 더한 점수 → 보낸 메일 수 → 받은 수 순. 0점은 뺀다."""
    tokens = query_tokens(query)
    scored = [(_score(p, tokens), p) for p in people]
    return [
        p
        for score, p in sorted(scored, key=lambda x: (-x[0], -x[1].sent, -x[1].received, x[1].address))
        if score
    ]
