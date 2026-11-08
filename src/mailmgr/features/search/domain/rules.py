"""입출력 없는 색인 텍스트·청크 규칙. 토큰 계산은 호출자가 제공한다."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Sequence
from itertools import groupby

TokenCounter = Callable[[str], int]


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


def split_chunks(text: str, count: TokenCounter, limit: int = 500) -> list[str]:
    if limit < 1:
        raise ValueError("청크 한도는 양수여야 한다")
    chunks: list[str] = []
    pending = ""

    def add(piece: str, separator: str) -> None:
        nonlocal pending
        if not piece.strip():
            return
        joined = pending + separator + piece if pending else piece
        if count(joined) <= limit:
            pending = joined
        else:
            if pending:
                chunks.append(pending.strip())
            pending = piece

    for paragraph in re.split(r"\n\s*\n", text.strip()):
        if not paragraph.strip():
            continue
        if count(paragraph) <= limit:
            add(paragraph, "\n\n")
            continue
        # 문단 안에 표가 붙어 있어도 표 줄들을 먼저 묶어 보존한다.
        units: list[str] = []
        for table, lines in groupby(paragraph.splitlines(), key=lambda line: line.lstrip().startswith("|")):
            rows = list(lines)
            block = "\n".join(rows)
            # 표 자체가 상한보다 길면 명세의 긴 문단 규칙대로 행 경계부터 나눈다.
            units.extend([block] if table and count(block) <= limit else rows)
        for unit in units:
            if count(unit) <= limit:
                add(unit, "\n")
                continue
            remaining = unit
            while remaining:
                piece = _prefix(remaining, count, limit)
                add(piece, "\n")
                remaining = remaining[len(piece) :]
    if pending:
        chunks.append(pending.strip())
    return chunks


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
    payload = json.dumps([list(texts), list(keywords)], ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()
