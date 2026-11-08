"""새 본문 끝의 서명 판별. 본문은 보존하고 서명인 접미부만 돌려준다."""

from __future__ import annotations

import re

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


def signature_of(body_md: str) -> str:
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
