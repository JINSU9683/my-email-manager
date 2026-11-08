"""추출 결과의 표 검증 도우미. 값과 행 경계를 함께 검사한다."""

from __future__ import annotations

import re


def cells(line: str) -> list[str]:
    assert line.startswith("|") and line.endswith("|"), line
    return [c.strip().replace(r"\|", "|") for c in re.split(r"(?<!\\)\|", line[1:-1])]


def tables(text: str) -> list[list[list[str]]]:
    blocks = re.findall(r"(?:^\|[^\n]*\|\n?)+", text, re.M)
    result = []
    for block in blocks:
        lines = block.splitlines()
        assert len(lines) >= 2 and all(re.fullmatch(r":?-+:?", c) for c in cells(lines[1])), block
        rows = [cells(line) for i, line in enumerate(lines) if i != 1]
        assert len({len(row) for row in rows}) == 1, block
        result.append(rows)
    return result
