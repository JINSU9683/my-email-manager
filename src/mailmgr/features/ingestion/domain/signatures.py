"""새 본문 끝의 서명 판별. 본문은 보존하고 서명인 접미부만 돌려준다.

두 규칙을 차례로 쓴다.
1. 앵커 규칙(`strip_signature`): 줄 머리 `T/M/F +82` 전화나 사용자 설정 문구를 앵커로 찾고,
   그 위의 짧은 비문장 줄을 거슬러 올라가며 흡수한다. 맺음말
   ("감사합니다.")은 문장이라 본문에 남는다.
2. 맺음말 규칙(`_closing_signature`): 앵커가 없으면 끝의 맺음말·`--` 구분선·영문 이름 줄부터를 서명으로 본다.
"""

from __future__ import annotations

import re
from functools import lru_cache

# ── 앵커 규칙 ──────────────────────────────────────────────────────────────
_HS = r"[^\S\r\n]"  # 줄을 넘지 않는 공백
# mailto: 링크는 본문 중간의 수신인 멘션에도 나오므로 앵커로 쓰지 않는다.
SIGNATURE_ANCHOR_RE = re.compile(
    # 전화: 줄 머리의 T/M/F 접두어와 +82 국가번호(Markdown 강조 `**T**`도 허용)
    rf"^(?:{_HS}|[*_>])*[TMF](?:{_HS}|[*_.:])*\+{_HS}?82",
    re.M,
)
_ADDRESS_PREFIX = re.compile(r"(?:mailto:|@)[^\s<>]*$", re.I)
SIGNATURE_LINE_RE = re.compile(r"^[-_=─]{3,}\s*$")
SENTENCE_END_RE = re.compile(r"(?:다|요|음|함|니다|습니다)[.!?~]?\s*$")
MAX_SIGNATURE_LINE = 60
_MARKUP = re.compile(r"[*`\\]")  # Markdown 강조·코드·이스케이프 기호는 판정에서 뺀다


@lru_cache(maxsize=32)
def _anchor_pattern(anchors: tuple[str, ...]) -> re.Pattern[str]:
    phrases = [f"{_HS}+".join(map(re.escape, words)) for phrase in anchors if (words := phrase.split())]
    if not phrases:
        return SIGNATURE_ANCHOR_RE
    return re.compile(SIGNATURE_ANCHOR_RE.pattern + rf"|(?P<custom>(?i:{'|'.join(phrases)}))", re.M)


def _judged(line: str) -> str:
    return _MARKUP.sub("", line).strip()


def looks_like_signature_line(line: str) -> bool:
    """앵커 위로 거슬러 올라갈 때 이 줄을 서명으로 흡수할지 판정한다."""
    stripped = _judged(line)
    if not stripped:
        return True  # 서명 안의 빈 줄
    if SIGNATURE_LINE_RE.match(stripped):
        return True  # 구분선
    if len(stripped) > MAX_SIGNATURE_LINE:
        return False  # 긴 줄은 본문
    # 한국어 문장 종결어미로 끝나면 본문, 아니면 이름·직책·조직·연락처 같은 짧은 비문장 줄
    return not SENTENCE_END_RE.search(stripped)


def _is_sentence(line: str) -> bool:
    return bool(SENTENCE_END_RE.search(_judged(line)))


def _anchor_is_trailing(lines: list[str], idx: int) -> bool:
    """보완 규칙: 앵커 줄과 그 아래가 본문 문장이 아니어야 끝 서명의 앵커로 쓴다.

    앵커 줄부터 끝까지는 길이와 상관없이 지우므로(긴 주소·면책 문구), 그 안에 한국어 문장이
    있으면 본문 중간에 나온 연락처·홈페이지로 보고 이 앵커를 건너뛴다.
    """
    return not any(_is_sentence(line) for line in lines[idx:])


def _anchored_start(segment: str, anchors: tuple[str, ...]) -> int | None:
    """앵커 규칙으로 찾은 서명 시작 위치(줄 머리). 없거나 본문 전체가 지워지면 None."""
    lines = segment.split("\n")
    starts = [0]
    for line in lines[:-1]:
        starts.append(starts[-1] + len(line) + 1)
    seen: set[int] = set()
    for match in _anchor_pattern(anchors).finditer(segment):
        idx = segment.count("\n", 0, match.start())
        if idx in seen:
            continue
        if match.lastgroup == "custom" and _ADDRESS_PREFIX.search(segment[starts[idx] : match.start()]):
            continue
        seen.add(idx)
        if not _anchor_is_trailing(lines, idx):
            continue
        boundary = idx
        for j in range(idx - 1, -1, -1):
            if not looks_like_signature_line(lines[j]):
                break
            boundary = j
        if not segment[: starts[boundary]].strip():
            return None  # 본문이 남지 않으면 오탐으로 보고 원문을 지킨다
        return starts[boundary]
    return None


def strip_signature(segment: str, anchors: tuple[str, ...] = ()) -> str:
    """새 본문 끝의 회사 서명 블록을 지운 본문. 앵커가 없거나 본문이 다 지워지면 원문 그대로."""
    start = _anchored_start(segment, anchors)
    return segment if start is None else segment[:start].rstrip()


# ── 맺음말 규칙(앵커가 없을 때) ─────────────────────────────────────────────
_CLOSING = re.compile(
    r"(?:드림|올림|배상|감사합니다|best regards|kind regards|regards|thanks)[.!。,\s]*$", re.I
)
_NAME = re.compile(r"[A-Z][a-z]+(?:[ -][A-Z][a-z]+){1,3}$")
_CONTACT = re.compile(r"@|\d[\d ()+.-]{6,}\d|(?:팀|부서|주식회사|㈜|Co\.,? Ltd|GmbH|Engineering)\b", re.I)


def _plain(line: str) -> str:
    return re.sub(r"[*_`\\]", "", line).strip()


def _signature_line(line: str) -> bool:
    text = _plain(line)
    if not text or re.fullmatch(r"!\[[^]]*\]\([^)]*\)", text):
        return True
    # 서명 뒤에 본문 문장·목록·표가 있으면 끝의 서명이 아니다.
    return len(text) <= 120 and not (
        re.match(r"^(?:[-*] |\d+[.)] |\|)", text) or re.search(r"(?:습니다|주세요|합니다)[.!。]?$", text)
    )


def _closing_signature(body_md: str) -> str:
    lines = body_md.splitlines(keepends=True)
    for i in range(len(lines) - 1, max(-1, len(lines) - 18), -1):
        line = _plain(lines[i])
        tail = lines[i + 1 :]
        if not all(_signature_line(s) for s in tail):
            continue
        if line == "--" or (len(line) <= 60 and _CLOSING.search(line)):
            return "".join(lines[i:]).strip()
        # 맺음말 없이 이름·회사·부서만 남긴 영문 서명도 있다.
        if _NAME.fullmatch(line) and any(_CONTACT.search(_plain(s)) for s in tail):
            return "".join(lines[i:]).strip()
    return ""


def signature_of(body_md: str, anchors: tuple[str, ...] = ()) -> str:
    """새 본문 끝의 서명 접미부. 앵커 규칙이 먼저고, 앵커가 없으면 맺음말 규칙을 쓴다."""
    start = _anchored_start(body_md, anchors)
    if start is not None:
        return body_md[start:].strip()
    return _closing_signature(body_md)
