"""인용과 원본을 읽고 비교할 때 쓰는 글자 줄 처리."""

from __future__ import annotations

import html
import re

# Markdown 꾸밈: 강조(`**`·`__`)와 백슬래시 이스케이프
_EMPHASIS_RE = re.compile(r"\*\*|__")
_ESCAPE_RE = re.compile(r"\\([\\`*_{}\[\]()<>#+.!|\-])")


def plain_line(line: str) -> str:
    """머리 줄 읽기 전에 Markdown 꾸밈을 벗긴다(HTML 강조·이스케이프가 남긴 흔적)."""
    return _EMPHASIS_RE.sub("", _ESCAPE_RE.sub(r"\1", line))


def header_value(value: str) -> str:
    return html.unescape(re.sub(r"\\([\\`*_{}\[\]()<>#+.!|\-])", r"\1", value)).strip()


def unquote(text: str) -> str:
    lines = text.splitlines()
    if not any(line.strip() for line in lines):
        return text
    if not all(line.lstrip().startswith(">") for line in lines if line.strip()):
        return text
    return "\n".join(re.sub(r"^\s*>\s?", "", line) for line in lines)


_URL_RE = re.compile(r"""\(?["']?(https?|mailto):[^\s)"']+["']?\)?""", re.I)
_IMAGE_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")


def normalize_line(line: str) -> str:
    """끼워 넣은 답변 판별용 비교 키: 링크 주소·이미지 자리표시자·글머리표·Markdown 기호·공백 차이를 무시한다.

    같은 메일도 원본(예: 순수 RTF)과 인용(예: HTML)에서 글머리표, 링크 표시, 줄 바꿈이 다르게 나온다.
    """
    if line.lstrip().startswith("|"):
        # 원본과 인용의 병합 표현이 달라도 반복된 같은 칸은 같은 내용이다.
        cells = re.split(r"(?<!\\)\|", line.strip().strip("|"))
        keys = [normalize_line(cell) for cell in cells]
        return "".join(k for i, k in enumerate(keys) if i == 0 or k != keys[i - 1])
    line = _IMAGE_RE.sub("", _URL_RE.sub("", line))
    line = re.sub(r"^[\s*_#>]+", "", line)  # 앞쪽 Markdown 기호(굵게 등)를 먼저 뗀다
    line = re.sub(r"^\s*((\d+[.)]|[-*•·])\s+)+", "", line)  # 목록 번호·글머리(두 번 붙은 경우 포함)
    return re.sub(r"[\s*_#>|`\\•·▪◦●○■□※-]+", "", line).lower()
