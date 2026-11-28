"""입출력 없는 색인 텍스트·청크 규칙. 토큰 계산은 호출자가 제공한다."""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from itertools import groupby, pairwise

TokenCounter = Callable[[str], int]
CHUNK_TOKENS = 500
MAIL_OVERLAP_TOKENS = 50
ATTACHMENT_TOKENS = 2000
ATTACHMENT_CHUNKS = 4
ATTACHMENT_KEYWORDS = 100
MAIL_KEYWORD_POS = ("NN", "NR", "NP", "VV", "VA", "XR", "SL", "SN", "SH")
ATTACHMENT_KEYWORD_POS = frozenset({"NNG", "NNP", "SL", "SN", "SH"})
_IDENTIFIER = re.compile(r"(?<![A-Za-z0-9])[A-Za-z0-9]+(?:[-_/][A-Za-z0-9]+)*(?![A-Za-z0-9])")
_EDITION_IDENTIFIER = re.compile(r"(?:v|ver|rev)[-_/]?[0-9]+(?:[-_/][0-9]+)*")


def _identifier_matches(text: str) -> Iterator[re.Match[str]]:
    for match in _IDENTIFIER.finditer(text):
        if re.search(r"[A-Za-z]", match[0]) and re.search(r"[0-9]", match[0]):
            yield match


def identifier_tokens(text: str) -> set[str]:
    """키워드 색인이 보존하는 식별자를 대소문자 없이 비교한다."""
    return {match[0].casefold() for match in _identifier_matches(text)}


def preservation_identifiers(text: str) -> set[str]:
    """짧은 코드와 판 표기는 일반 키워드 검색에서만 쓴다."""
    return {
        token
        for token in identifier_tokens(text)
        if sum(c.isalnum() for c in token) >= 4 and _EDITION_IDENTIFIER.fullmatch(token) is None
    }


def attachment_prefix(text: str, count: TokenCounter) -> str:
    return _prefix(text, count, ATTACHMENT_TOKENS)


def attachment_keywords(tokens: Sequence[tuple[str, str]]) -> list[str]:
    """첨부 하나의 빈도·첫 등장 순으로 정한다. 전체 메일함 통계는 쓰지 않는다."""
    frequencies = Counter(form for form, tag in tokens if form and tag in ATTACHMENT_KEYWORD_POS)
    # Counter의 삽입 순서와 stable sort로 같은 빈도의 첫 등장 순서를 보존한다.
    if len(frequencies) > ATTACHMENT_KEYWORDS:
        return sorted(frequencies, key=lambda word: -frequencies[word])[:ATTACHMENT_KEYWORDS]
    return list(frequencies)


def keyword_tokens(
    text: str, tokens: Sequence[tuple[str, str, int, int]], *, attachment: bool = False
) -> list[tuple[str, str]]:
    """형태소 위치로 영문 품번을 보존하고 숫자에 붙은 단위도 남긴다."""
    identifiers = list(_identifier_matches(text))
    result: list[tuple[str, str]] = []
    emitted: set[int] = set()
    previous_tag, previous_end = "", -1
    identifier_index = 0
    for form, tag, start, end in tokens:
        while identifier_index < len(identifiers) and identifiers[identifier_index].end() <= start:
            identifier_index += 1
        identifier = identifiers[identifier_index] if identifier_index < len(identifiers) else None
        if identifier is not None and not (identifier.start() <= start and end <= identifier.end()):
            identifier = None
        if identifier is not None:
            if identifier.start() not in emitted:
                result.append((identifier[0], "SL"))
                emitted.add(identifier.start())
        else:
            # Kiwi는 원·개·대 같은 단위를 NNB로 나눈다. 숫자 바로 뒤일 때만 허용한다.
            unit = attachment and tag == "NNB" and previous_tag == "SN" and start == previous_end
            result.append((form, "SN" if unit else tag))
        previous_tag, previous_end = tag, end
    return result


def clean_text(markdown: str) -> str:
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", markdown)
    return re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text).strip()


def without_signature(body: str, signature: str) -> str:
    text, signature = body.strip(), signature.strip()
    return text[: -len(signature)].rstrip() if signature and text.endswith(signature) else text


def is_short_reply(plain_body: str, has_files: bool) -> bool:
    return not has_files and len("".join(plain_body.split())) <= 20


def _prefix(text: str, count: TokenCounter, limit: int) -> str:
    if count(text) <= limit:
        return text
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if count(text[:mid]) <= limit:
            lo = mid
        else:
            hi = mid - 1
    if not lo:
        raise ValueError("한 글자가 청크 토큰 한도를 넘는다")
    return text[:lo]


def source_text(part: str, text: str, *, signature: str = "", description: str = "") -> str:
    """위치의 기준이 되는 원천 글. 색인과 미리보기는 이 규칙을 공유한다."""
    if part == "mail_body":
        text = without_signature(text, signature)
    elif part == "image_text":
        text = description + "\n" + text
    elif part not in {"attachment_text", "scan_text"}:
        raise ValueError(f"알 수 없는 원천 칸: {part}")
    return clean_text(text)


def split_chunks(
    text: str, count: TokenCounter, limit: int = CHUNK_TOKENS, *, overlap: int = 0
) -> list[tuple[int, int]]:
    """원천 글을 바꾸지 않고 문단·표·줄·토큰 창 경계의 위치를 돌려준다."""
    if limit < 1:
        raise ValueError("청크 한도는 양수여야 한다")
    if not 0 <= overlap < limit:
        raise ValueError("겹침은 0 이상이고 청크 한도보다 작아야 한다")
    chunks: list[tuple[int, int]] = []
    pending: tuple[int, int] | None = None

    def add(start: int, end: int) -> None:
        nonlocal pending
        while start < end and text[start].isspace():
            start += 1
        while end > start and text[end - 1].isspace():
            end -= 1
        if start == end:
            return
        if pending is not None and count(text[pending[0] : end]) <= limit:
            pending = pending[0], end
        else:
            if pending is not None:
                chunks.append(pending)
            pending = start, end

    boundaries = [0, *[m.end() for m in re.finditer(r"\n\s*\n", text)], len(text)]
    for start, end in pairwise(boundaries):
        paragraph = text[start:end]
        if not paragraph.strip():
            continue
        if count(paragraph) <= limit:
            add(start, end)
            continue
        lines: list[tuple[int, int]] = []
        offset = start
        for line in paragraph.splitlines(keepends=True):
            lines.append((offset, offset + len(line)))
            offset += len(line)
        # 문단에 붙은 표도 한 덩어리로 보존한다. 큰 표는 행 경계부터 나눈다.
        for table, group in groupby(lines, key=lambda span: text[span[0] : span[1]].lstrip().startswith("|")):
            rows = list(group)
            block = rows[0][0], rows[-1][1]
            units = [block] if table and count(text[block[0] : block[1]]) <= limit else rows
            for left, right in units:
                forced = count(text[left:right]) > limit
                if forced and pending is not None:
                    chunks.append(pending)
                    pending = None
                while left < right:
                    piece = _prefix(text[left:right], count, limit)
                    end = left + len(piece)
                    add(left, end)
                    if end == right:
                        break
                    if forced and overlap:
                        # 이 줄 안에서만 끝 overlap 토큰의 원천 위치를 되짚는다.
                        lo, hi = left + 1, end
                        while lo < hi:
                            mid = (lo + hi) // 2
                            if count(text[mid:end]) <= overlap:
                                hi = mid
                            else:
                                lo = mid + 1
                        left = lo
                    else:
                        left = end
    if pending is not None:
        chunks.append(pending)
    return chunks


def index_spans(part: str, text: str, count: TokenCounter) -> list[tuple[int, int]]:
    """원천 칸에 따른 색인 상한과 겹침. 위치는 정리된 전체 원천을 기준으로 한다."""
    if part in {"attachment_text", "scan_text"}:
        text = attachment_prefix(text, count)
        spans: list[tuple[int, int]] = []
        start = 0
        # 첨부는 문단 크기에 따라 앞 2,000토큰 일부가 밀려나지 않게 네 토큰 창에 담는다.
        for _ in range(ATTACHMENT_CHUNKS):
            while start < len(text) and text[start].isspace():
                start += 1
            if start == len(text):
                break
            end = start + len(_prefix(text[start:], count, CHUNK_TOKENS))
            spans.append((start, len(text[:end].rstrip())))
            start = end
        return spans
    return split_chunks(text, count, overlap=MAIL_OVERLAP_TOKENS if part in {"mail_body", "quote"} else 0)


def context_lines(
    title: str, summary: str, relations: Sequence[str], count: TokenCounter, limit: int = 300
) -> tuple[str, str]:
    """제목·요약을 우선 남기고 뒤쪽 관계부터 자른다. 본문은 두 반환값 사이에 둔다."""
    prefix = "\n".join(x.strip() for x in (title, summary) if x.strip())
    prefix = _prefix(prefix, count, limit) if prefix else ""
    kept: list[str] = []
    for relation in relations:
        candidate = "\n".join([prefix, *kept, relation.strip()]).strip()
        if count(candidate) > limit:
            break
        if relation.strip():
            kept.append(relation.strip())
    return prefix, "\n".join(kept)


def vector_text(prefix: str, chunk: str, suffix: str = "") -> str:
    return "\n".join(x for x in (prefix, chunk, suffix) if x)


def input_fingerprint(texts: Sequence[str], keywords: Sequence[str] = ()) -> str:
    policy = [
        CHUNK_TOKENS,
        MAIL_OVERLAP_TOKENS,
        ATTACHMENT_TOKENS,
        ATTACHMENT_CHUNKS,
        ATTACHMENT_KEYWORDS,
        sorted(ATTACHMENT_KEYWORD_POS),
        "attachment-limits-v1",
    ]
    payload = json.dumps([policy, list(texts), list(keywords)], ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()
