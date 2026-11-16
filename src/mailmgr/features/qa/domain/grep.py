"""글자 찾기: 정규식 없이 NFC·소문자·공백 무시로 줄을 맞춘다."""

import unicodedata

from mailmgr.features.qa.domain.excerpt import MAX_CHARS, MIN_CHARS

LINE_CHARS = 300


def squash(text: str) -> str:
    return "".join(unicodedata.normalize("NFC", text).casefold().split())


def like_key(text: str) -> str:
    """SQL LIKE 사전 거르기에 쓸 질의: NFC로 맞추고 공백만 지운다.

    공백을 지운 열과 비교한다. 대소문자는 LIKE가 ASCII만 무시하므로 casefold하지 않는다
    (예: casefold는 'µ'를 'μ'로 바꿔 원문과 달라진다).
    """
    return "".join(unicodedata.normalize("NFC", text).split())


def _window(line: str, key: str) -> str:
    """LINE_CHARS를 넘는 줄은 맞은 곳을 가운데 둔 연속 글자로 자른다."""
    if len(line) <= LINE_CHARS:
        return line
    # 원문 위치를 찾으려고 공백을 지운 글자마다 원래 위치를 기억한다.
    positions = [i for i, ch in enumerate(unicodedata.normalize("NFC", line)) if not ch.isspace()]
    found = squash(line).find(key)
    if found < 0 or len(positions) != len(squash(line)):
        return line[:LINE_CHARS]
    start, end = positions[found], positions[min(found + len(key), len(positions)) - 1] + 1
    left = max(0, min(start - (LINE_CHARS - (end - start)) // 2, len(line) - LINE_CHARS))
    return line[left : left + LINE_CHARS].strip()


def matching_lines(source: str, text: str) -> list[str]:
    """source에서 text가 든 줄. 공백을 뺀 길이가 근거 최소 길이보다 짧은 줄은 앞뒤 줄을 붙인다."""
    key = squash(text)
    if not key:
        return []
    lines = unicodedata.normalize("NFC", source).splitlines()
    result: list[str] = []
    for index, raw in enumerate(lines):
        line = raw.strip()
        if key not in squash(line):
            continue
        line = _window(line, key)
        before, after = index - 1, index + 1
        while len(squash(line)) < MIN_CHARS and (before >= 0 or after < len(lines)):
            if before >= 0:
                line = lines[before].strip() + "\n" + line
                before -= 1
            if len(squash(line)) < MIN_CHARS and after < len(lines):
                line = line + "\n" + lines[after].strip()
                after += 1
        if MIN_CHARS <= len(squash(line)) <= MAX_CHARS and line not in result:
            result.append(line)
    return result
