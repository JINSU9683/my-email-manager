"""파싱 실패 진단 파일의 원문 발췌: 실패 지점 앞 500자와 실패 지점부터 1000자(2026-12-02 사용자 결정).

화면에서 원본 HTML을 복사하면 긴 줄이 잘려 실패 원인을 넘기기 어려웠다. 발췌는 상세 응답에만 담고 파일은
화면이 만든다(서버는 원문을 저장하지 않는다).

실패 지점:
- 표시 요소로 자른 인용은 그 표시 요소 시작 태그(`marker`).
- 표시 요소 안에서 글자 규칙으로 다시 나눈 인용, 첫 표시 요소 앞의 글자 인용, HTML 없는 본문은 그 범위에서
  머리글(없으면 인용 본문) 앞 줄의 긴 낱말이 원문에 나오는 자리(`anchor`). 못 찾으면 범위 시작(`range_start`).
"""

from __future__ import annotations

import re
from typing import Any

from mailmgr.features.ingestion.body import Body
from mailmgr.features.ingestion.domain.quotes import Segment
from mailmgr.features.ingestion.html import marker_index, marker_offsets

BEFORE = 500
AFTER = 1000
# 원문에서 찾을 낱말: Markdown 기호·HTML 특수 문자·공백이 없는 4자 이상. 원문은 낱말 사이에 태그·줄바꿈·
# 엔티티가 낄 수 있어 낱말 하나씩 찾는다.
_TOKEN_RE = re.compile(r"[^\s<>&\"'*_\\\[\]()#|`:;,]{4,}")
_BODY_RE = re.compile(r"<body\b", re.I)
_ANCHOR_LINES = 3
_ANCHOR_TOKENS = 12


def quote_excerpt(body: Body, segments: list[Segment], target: Segment) -> dict[str, Any] | None:
    """`target` 인용의 실패 지점 앞뒤 원문. 본문에 HTML도 글도 없으면 None."""
    if body.html is not None:
        source, kind = body.html, "html"
        start, end, point = _html_range(source, segments, target)
        # 정규화는 머리(<title> 등)를 지운다. 머리와 본문에 같은 낱말이 있어도 본문에서 실패 지점을 찾는다.
        if (opening := _BODY_RE.search(source)) is not None and start < opening.start() < end:
            start = opening.start()
    elif body.text:
        source, kind = body.text, "text"
        start, end, point = 0, len(source), None
    else:
        return None
    how = "marker"
    if point is None:
        found = _anchor(source, target, start, end)
        point, how = (found, "anchor") if found is not None else (start, "range_start")
    return {
        "kind": kind,
        "how": how,
        "point": point,
        "length": len(source),
        "before": source[max(0, point - BEFORE) : point],
        "after": source[point : point + AFTER],
    }


def _html_range(source: str, segments: list[Segment], target: Segment) -> tuple[int, int, int | None]:
    """(찾을 범위 시작, 끝, 표시 요소 위치 또는 None)."""
    offsets = marker_offsets(source)
    if offsets is None:
        return 0, len(source), None
    own = marker_index(target.raw_html)
    if own is not None and own < len(offsets):
        return offsets[own], len(source), offsets[own]
    # 표시 요소 없이 글자 규칙으로 나뉜 인용: 앞쪽에서 가장 가까운 표시 요소 조각 안에 있다.
    index = next((i for i, s in enumerate(segments) if s is target), len(segments))
    parent = next(
        (m for s in reversed(segments[:index]) if (m := marker_index(s.raw_html)) is not None), None
    )
    # 경계가 아니라고 판정된 후보도 번호를 차지하므로, 범위 끝은 조각을 실제로 연 다음 표시 요소다
    used = sorted({m for s in segments if (m := marker_index(s.raw_html)) is not None and m < len(offsets)})
    if parent is None or parent >= len(offsets):
        return 0, offsets[used[0]] if used else len(source), None
    end = next((offsets[m] for m in used if m > parent), len(source))
    return offsets[parent], end, None


def _anchor(source: str, target: Segment, start: int, end: int) -> int | None:
    lines = [line for line in (target.header.raw if target.header else "").splitlines() if line.strip()]
    if not lines:
        lines = [line for line in target.text.splitlines() if line.strip()]
    tokens = list(dict.fromkeys(t for line in lines[:_ANCHOR_LINES] for t in _TOKEN_RE.findall(line)))
    for token in sorted(tokens, key=len, reverse=True)[:_ANCHOR_TOKENS]:
        if (found := source.find(token, start, end)) >= 0:
            return found
    return None
