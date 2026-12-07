"""회신 대상을 참고한 메일 요약 규칙과 입력 조립 시험."""

from __future__ import annotations

from mailmgr.features.interpretation.domain.rules import (
    REPLY_BODY_CHARS,
    ReplyContext,
    clip_words,
    summary_rule,
)


def test_short_reply_goes_to_model() -> None:
    assert summary_rule("네, 그렇게 진행하겠습니다.", "indexed", has_reply=True) == ("llm", "")
    assert summary_rule("네, 그렇게 진행하겠습니다.", "indexed") == ("body", "네, 그렇게 진행하겠습니다.")
    assert summary_rule("짧은 기록", "record_only", has_reply=True) == ("record_only", "짧은 기록")


def test_clip_words_cuts_at_word_boundary() -> None:
    assert REPLY_BODY_CHARS == 1500
    assert clip_words("가나 다라 마바", 100) == "가나 다라 마바"
    out = clip_words("가나다 " * 600, 1500)
    assert len(out) <= 1500 and out.endswith("…") and not out[:-1].endswith(" ")


def test_reply_payload_excludes_mail_id() -> None:
    ctx = ReplyContext("parent", 7, "김가상", "검토 요청", ("표.xlsx",))
    assert ctx.payload() == {
        "source": "parent",
        "sender": "김가상",
        "body": "검토 요청",
        "attachments": ["표.xlsx"],
    }
