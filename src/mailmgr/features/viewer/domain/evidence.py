"""정규화 조각과 원본 본문의 공백 차이를 무시하는 위치 찾기."""

from __future__ import annotations

import re


def find_evidence(body: str, chunk: str) -> tuple[int, int] | None:
    positions = [i for i, char in enumerate(body) if not char.isspace()]
    compact = "".join(body[i] for i in positions)
    # 전체 조각 → 앞쪽 몇 문장 → 가장 긴 일치 문장 순서로 시도한다.
    sentences = [s.strip() for s in re.split(r"(?<=[.!?。])\s+|\n+|\|", chunk) if s.strip()]
    candidates = [chunk, " ".join(sentences[:3]), *sorted(sentences, key=len, reverse=True)]
    for candidate in candidates:
        needle = "".join(c for c in candidate if not c.isspace())
        if len(needle) < 3:
            continue
        at = compact.find(needle)
        if at >= 0:
            return positions[at], positions[at + len(needle) - 1] + 1
    return None
