"""서명 칸 나누기 응답 읽기. 순수 함수다."""

import json

from mailmgr.core.contacts import FIELD_NAMES, SignatureFields

FIELD_CHARS = 60


def parse_signature_reply(text: str) -> SignatureFields:
    """`{"org","dept","title"}` JSON. null·없는 키는 빈 글, 다른 키·긴 값·다른 형식은 ValueError."""
    value = json.loads(text.strip().removeprefix("```json").removesuffix("```").strip())
    if not isinstance(value, dict):
        raise ValueError("서명 칸 응답은 JSON 객체여야 한다")
    extra = set(value) - set(FIELD_NAMES)
    if extra:
        raise ValueError(f"서명 칸 응답에 모르는 키: {sorted(extra)}")
    found: dict[str, str] = {}
    for name in FIELD_NAMES:
        raw = value.get(name)
        if raw is None:
            continue
        if not isinstance(raw, str):
            raise ValueError(f"{name}은 글이어야 한다")
        text_value = " ".join(raw.split())
        if len(text_value) > FIELD_CHARS:
            raise ValueError(f"{name}이 {FIELD_CHARS}자를 넘는다")
        found[name] = text_value
    return SignatureFields(**found)
