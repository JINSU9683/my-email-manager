"""근거 문장은 원천 글에 있는 글자만 허용한다."""

import re
import unicodedata

MIN_CHARS, MAX_CHARS = 8, 300
MAX_PIECES, MIN_PIECE = 3, 3
_MARKS = re.compile(r"[|*`]")


def compact_excerpt(text: str) -> str:
    """인용 비교에 쓰는 유니코드·공백 정규화."""
    return "".join(unicodedata.normalize("NFC", text).split())


def find_excerpt(source: str, excerpt: str) -> bool:
    """NFC·공백 정규화 뒤 8~300자의 조각을 겹치지 않는 순서로 찾는다."""
    quote = compact_excerpt(excerpt)
    if not MIN_CHARS <= len(quote) <= MAX_CHARS:
        return False
    pieces = [piece for piece in re.split(r"…|\.{3}", quote) if piece]
    if not pieces:
        return False
    text, offset = compact_excerpt(source), 0
    for piece in pieces:
        found = text.find(piece, offset)
        if found < 0:
            return False
        offset = found + len(piece)
    return True


def _covered(line: str, quote: str) -> bool:
    """quote가 line 안에서 순서대로 이어지는 조각 MAX_PIECES개 이하로 모두 덮이는지 본다."""
    offset = start = 0
    for _ in range(MAX_PIECES):
        size, found = len(quote) - start, -1
        while size >= MIN_PIECE:
            found = line.find(quote[start : start + size], offset)
            if found >= 0:
                break
            size -= 1
        if found < 0:
            return False
        offset, start = found + size, start + size
        if start == len(quote):
            return True
    return False


def source_line(source: str, excerpt: str) -> str | None:
    """글자 비교에서 떨어진 근거 문장과 맞는 원문 한 줄. 표 기호·강조 기호 차이와 건너뛴 칸을 받아 준다."""
    quote = _MARKS.sub("", compact_excerpt(re.sub(r"…|\.{3}", "", excerpt)))
    if not MIN_CHARS <= len(quote) <= MAX_CHARS:
        return None
    for raw in unicodedata.normalize("NFC", source).splitlines():
        line = raw.strip()
        if MIN_CHARS <= len(compact_excerpt(line)) <= MAX_CHARS and _covered(
            _MARKS.sub("", compact_excerpt(line)), quote
        ):
            return line
    return None


def matched_excerpt(source: str, excerpt: str) -> str | None:
    """그대로 등록할 인용이나 표 기호 등으로 보정한 원문 줄."""
    return excerpt if find_excerpt(source, excerpt) else source_line(source, excerpt)


_SEPARATOR = re.compile(r"^\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)*\|?$")


def table_header(source: str, excerpt: str) -> str | None:
    """근거 문장이 Markdown 표의 본문 행이면 그 표의 머리글 행. 아니면 None."""
    quote = _MARKS.sub("", compact_excerpt(re.split(r"…|\.{3}", excerpt)[0]))[:12]
    if len(quote) < 3:
        return None
    lines = [line.strip() for line in unicodedata.normalize("NFC", source).splitlines()]
    for index, line in enumerate(lines):
        if not line.startswith("|") or quote not in _MARKS.sub("", compact_excerpt(line)):
            continue
        top = index
        while top > 0 and lines[top - 1].startswith("|"):
            top -= 1
        if top + 1 < len(lines) and _SEPARATOR.match(lines[top + 1]) and index > top + 1:
            return lines[top]
        return None
    return None
