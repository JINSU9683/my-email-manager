"""머리 항목 상태: 빠진 항목을 "원본에 없음"과 "파서가 고칠 수 있는 실패"로 나눈다(일반화 계획 5단계).

`QuoteHeader.absent`는 머리만 보고 원본에 없다고 본 항목이다. 여기서 인용 본문과 앞 조각을 함께 보고,
진짜 실패를 숨기지 않도록 세 경우를 다시 읽지 못함으로 돌린다: 인용 본문이 비었을 때(보낸 사람 한 줄만 든 빈
인용, 원인 모름), 인용 본문 앞쪽에 그 항목 줄이 있을 때(머리가 중간에서 잘림), 앞 조각 끝에 그 항목 줄이
있을 때(머리 시작을 늦게 잡음).
"""

from __future__ import annotations

from typing import Literal

from mailmgr.features.ingestion.domain.quote_labels import read_label
from mailmgr.features.ingestion.domain.quotes import QuoteHeader, missing_fields

Status = Literal["ok", "absent_in_source", "unreadable", "garbled", "no_header"]
FIELDS = ("sender", "sent", "to")
FIXABLE: frozenset[Status] = frozenset({"unreadable", "garbled", "no_header"})
_HEAD_LINES = 8
_LABEL_KEY = {"sender": "from", "sent": "sent", "to": "to"}


def _labels(lines: list[str]) -> set[str]:
    return {label.key for line in lines if (label := read_label(line.lstrip("> ").strip())) is not None}


def _nearby_labels(body: str, before: str) -> set[str]:
    head = [line for line in body.splitlines() if line.strip()][:_HEAD_LINES]
    tail = [line for line in before.splitlines() if line.strip()][-_HEAD_LINES:]
    return _labels(head) | _labels(tail)


def field_status(
    header: QuoteHeader | None, body: str = "", before: str = "", *, header_absent: bool = False
) -> dict[str, Status]:
    """`body`는 인용 본문, `before`는 바로 앞 조각(새 본문이나 바깥 인용)의 글이다.

    `header_absent`는 원본에도 머리가 없는 인용(서명 경계의 머리 없는 인용)이다. 세 항목 모두 원본에 없음이다
    (2026-12-06 사용자 결정).
    """
    if header is None or not header.raw.strip():
        return dict.fromkeys(FIELDS, "absent_in_source" if header_absent else "no_header")
    missing = set(missing_fields(header))
    at_head: set[str] | None = None
    out: dict[str, Status] = {}
    for key in FIELDS:
        label = _LABEL_KEY[key]
        if key not in missing:
            out[key] = "ok"
        elif label in header.garbled:
            out[key] = "garbled"
        elif key in header.absent and body.strip():
            if at_head is None:
                at_head = _nearby_labels(body, before)
            out[key] = "unreadable" if label in at_head else "absent_in_source"
        else:
            out[key] = "unreadable"
    return out


def fixable_fields(
    header: QuoteHeader | None, body: str = "", before: str = "", *, header_absent: bool = False
) -> list[str]:
    """빠진 항목 가운데 파서가 고칠 수 있는 것(읽지 못함·깨진 글자·머리 없음)."""
    status = field_status(header, body, before, header_absent=header_absent)
    return [key for key, value in status.items() if value in FIXABLE]


def absent_fields(
    header: QuoteHeader | None, body: str = "", before: str = "", *, header_absent: bool = False
) -> list[str]:
    """빠진 항목 가운데 원본에 없는 것."""
    status = field_status(header, body, before, header_absent=header_absent)
    return [key for key, value in status.items() if value == "absent_in_source"]
