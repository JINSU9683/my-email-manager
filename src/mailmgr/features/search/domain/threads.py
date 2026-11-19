"""스레드 카드의 벡터 입력 규칙."""

from __future__ import annotations

import hashlib
from collections.abc import Sequence

from mailmgr.features.search.domain.rules import TokenCounter, _prefix

THREAD_TOKENS = 500


def thread_vector_text(title: str, summary: str, lines: Sequence[str], count: TokenCounter) -> str:
    """제목과 요약 다음에 메일 줄을 보낸 순서대로 붙인다. 한도를 넘으면 가장 오래된 줄부터 뺀다."""
    heading = "\n".join(text for value in (title, summary) if (text := " ".join(value.split())))
    mail_lines = [text for line in lines if (text := " ".join(line.split()))]
    for start in range(len(mail_lines)):
        text = "\n".join(value for value in (heading, *mail_lines[start:]) if value)
        if count(text) <= THREAD_TOKENS:
            return text
    return _prefix(heading, count, THREAD_TOKENS)


def thread_input_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
