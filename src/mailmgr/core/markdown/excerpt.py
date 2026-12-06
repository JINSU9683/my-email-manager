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
_SENTENCE_SPLIT = re.compile(r"""[.!?。！？]+["'”’」』)\]]*(?=[ \t]+)""")
_NUMBERED_PREFIX = re.compile(r"\d+[.)][ \t]+")


def _nfc_clusters(text: str) -> list[tuple[str, int, int]]:
    """원문의 NFC 글자마다 원래 문자열의 (시작, 끝) 범위를 돌려준다."""
    if unicodedata.normalize("NFC", text) == text:
        return [(ch, i, i + 1) for i, ch in enumerate(text)]
    clusters: list[tuple[str, int, int]] = []
    i, n = 0, len(text)
    while i < n:
        start = i
        code = ord(text[i])
        i += 1
        # 한글 분해 자모(L + V + 선택 T)를 한 음절 묶음으로 잡는다.
        if 0x1100 <= code <= 0x115F:
            while i < n and 0x1160 <= ord(text[i]) <= 0x11A7:
                i += 1
            while i < n and 0x11A8 <= ord(text[i]) <= 0x11FF:
                i += 1
        while i < n and unicodedata.combining(text[i]) != 0:
            i += 1
        for ch in unicodedata.normalize("NFC", text[start:i]):
            clusters.append((ch, start, i))
    return clusters


def _locate_normalized(
    source: str, excerpt: str, *, strip_marks: bool, min_chars: int = 1
) -> tuple[int, int] | None:
    raw_quote = compact_excerpt(excerpt)
    norm_quote = _MARKS.sub("", raw_quote) if strip_marks else raw_quote
    if not min_chars <= len(norm_quote) <= MAX_CHARS:
        return None
    pieces = [
        _MARKS.sub("", piece) if strip_marks else piece for piece in re.split(r"…|\.{3}", raw_quote) if piece
    ]
    pieces = [piece for piece in pieces if piece]
    if not pieces:
        return None
    chars: list[str] = []
    starts: list[int] = []
    ends: list[int] = []
    for ch, s, e in _nfc_clusters(source):
        if ch.isspace() or (strip_marks and _MARKS.fullmatch(ch)):
            continue
        chars.append(ch)
        starts.append(s)
        ends.append(e)
    text = "".join(chars)
    offset = 0
    first_pos: int | None = None
    last_end = 0
    for piece in pieces:
        found = text.find(piece, offset)
        if found < 0:
            return None
        if first_pos is None:
            first_pos = found
        offset = found + len(piece)
        last_end = offset
    if first_pos is None or last_end <= first_pos:
        return None
    return starts[first_pos], ends[last_end - 1]


def locate_excerpt(source: str, quote: str) -> tuple[int, int] | None:
    """원문 안 인용의 (시작, 끝) 위치. NFC·공백·표/강조 기호 정규화와 짧은 회신 예외를 쓴다."""
    src_compact, quote_compact = compact_excerpt(source), compact_excerpt(quote)
    if 1 <= len(src_compact) < MIN_CHARS and quote_compact == src_compact:
        first = next((i for i, ch in enumerate(source) if not ch.isspace()), None)
        last = next((i for i in range(len(source) - 1, -1, -1) if not source[i].isspace()), None)
        if first is not None and last is not None:
            return first, last + 1
    located = _locate_normalized(source, quote, strip_marks=True, min_chars=1)
    if located is not None:
        return located
    return _locate_normalized(source, quote, strip_marks=False, min_chars=1)


def quote_matches(source: str, quote: str) -> bool:
    """이슈 카드 근거 인용 대조. 8~300자 정규화 대조와 짧은 회신(1~7자 전체 일치) 예외를 쓴다."""
    src_compact, quote_compact = compact_excerpt(source), compact_excerpt(quote)
    if 1 <= len(src_compact) < MIN_CHARS and quote_compact == src_compact:
        return True
    if find_excerpt(source, quote):
        return True
    return _locate_normalized(source, quote, strip_marks=True, min_chars=MIN_CHARS) is not None


def split_sentences(text: str) -> list[tuple[int, int]]:
    """문장 경계(.!?。！？ 뒤 공백, 줄바꿈, 목록·표 행 시작)로 나눈 (시작, 끝) 위치 목록."""
    spans: list[tuple[int, int]] = []
    for line_match in re.finditer(r"[^\r\n]+", text):
        raw_start, raw_end = line_match.span()
        segment = text[raw_start:raw_end]
        lead = len(segment) - len(segment.lstrip())
        trail = len(segment) - len(segment.rstrip())
        s, e = raw_start + lead, raw_end - trail
        if s >= e:
            continue
        stripped = text[s:e]
        if stripped.startswith("|"):
            spans.append((s, e))
            continue
        numbered = _NUMBERED_PREFIX.match(stripped)
        scan_from = s + numbered.end() if numbered else s
        cur = s
        for split_match in _SENTENCE_SPLIT.finditer(text, scan_from, e):
            part_end = split_match.end()
            part = text[cur:part_end]
            p_lead = len(part) - len(part.lstrip())
            p_trail = len(part) - len(part.rstrip())
            ps, pe = cur + p_lead, part_end - p_trail
            if ps < pe:
                spans.append((ps, pe))
            cur = part_end
        if cur < e:
            tail = text[cur:e]
            t_lead = len(tail) - len(tail.lstrip())
            t_trail = len(tail) - len(tail.rstrip())
            ts, te = cur + t_lead, e - t_trail
            if ts < te:
                spans.append((ts, te))
    return spans


def excerpt_context(
    source: str, quote: str, *, sentences: int = 2, limit: int = 600
) -> tuple[str, str, str] | None:
    """원문에서 인용과 앞뒤 문장 맥락을 (앞, 인용 부분, 뒤)로 돌려준다."""
    span = locate_excerpt(source, quote)
    if span is None:
        return None
    hit_start, hit_end = span
    hit = source[hit_start:hit_end]
    if limit <= 0:
        return "", "", ""
    if len(hit) >= limit:
        return "", hit[:limit], ""
    sents = split_sentences(source)
    if sents:
        first_idx = next((i for i, (_, end) in enumerate(sents) if end > hit_start), len(sents) - 1)
        last_idx = max(
            (i for i, (start, _) in enumerate(sents) if start < hit_end),
            default=first_idx,
        )
        if last_idx < first_idx:
            last_idx = first_idx
        before_start = sents[max(0, first_idx - sentences)][0]
        after_end = sents[min(len(sents) - 1, last_idx + sentences)][1]
        before = source[min(before_start, hit_start) : hit_start]
        after = source[hit_end : max(after_end, hit_end)]
    else:
        before, after = "", ""
    room = limit - len(hit)
    if len(before) + len(after) > room:
        half = room // 2
        if len(before) <= half:
            after = after[: room - len(before)]
        elif len(after) <= room - half:
            before = before[len(before) - (room - len(after)) :]
        else:
            before = before[len(before) - half :]
            after = after[: room - half]
    return before, hit, after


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
