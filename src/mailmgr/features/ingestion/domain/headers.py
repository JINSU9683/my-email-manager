"""전송 헤더에서 자동 발송 표시를 읽는다(등재 판정 설계 "판정 순서" 3번). 입출력 없는 순수 함수다."""

from __future__ import annotations

import re

_FIELD_RE = re.compile(r"^([A-Za-z][A-Za-z0-9-]*):[ \t]*(.*(?:\r?\n[ \t]+.*)*)", re.M)


def auto_markers(headers: str | None) -> list[str]:
    """자동 발송 표시 목록.

    예: `auto-submitted:auto-generated`, `precedence:bulk`, `list-id`, `list-unsubscribe`.
    """
    found: set[str] = set()
    for name, value in _FIELD_RE.findall(headers or ""):
        key = name.lower()
        v = " ".join(value.split()).lower()
        if key == "auto-submitted" and v and not v.startswith("no"):
            found.add(f"auto-submitted:{v.split(';')[0].strip()}")
        elif key == "precedence" and v in ("bulk", "list", "junk"):
            found.add(f"precedence:{v}")
        elif key in ("list-id", "list-unsubscribe"):
            found.add(key)
        elif key == "x-auto-response-suppress" and v in ("all", "oof, autoreply", "autoreply"):
            found.add("x-auto-response-suppress")
    return sorted(found)
