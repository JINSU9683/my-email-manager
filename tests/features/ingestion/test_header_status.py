"""머리 항목 상태(일반화 5단계): 빠진 항목을 "원본에 없음"과 "읽지 못함"으로 나눈다. 이름·주소는 가상이다."""

from __future__ import annotations

import pytest

from mailmgr.features.ingestion.domain.header_status import absent_fields, field_status, fixable_fields
from mailmgr.features.ingestion.domain.quotes import parse_header, parse_wrote
from mailmgr.features.ingestion.html import markdown_of, split_html

BODY = "빈 보관대에는 보안핀이 두 개 들어 있습니다."


def test_sender_only_block_header_has_other_fields_absent_in_source() -> None:
    # v1.3.1 R09: 회신 표시 안 머리가 보낸 사람 한 줄뿐(원문에 시각·받는 사람·제목이 없다)
    header = parse_header("보낸 사람: 가상인 <sender@example.test>")
    assert header.sent_absent
    absent = "absent_in_source"
    assert field_status(header, BODY) == {"sender": "ok", "sent": absent, "to": absent}
    assert fixable_fields(header, BODY) == []
    assert absent_fields(header, BODY) == ["sent", "to"]


def test_html_sender_only_reply_container() -> None:
    html = (
        "<p>이전 발신 내용은 발신자 표시가 있는 부분부터 인용합니다.</p><hr>"
        '<div id="divRplyFwdMsg"><b>보낸 사람</b><b>:</b> 가상인 &lt;'
        '<a href="mailto:sender@example.test">sender@example.test</a>&gt;<br><br></div>'
        f"<p>{BODY}</p>"
    )
    segs = split_html(html, lambda node: markdown_of(node, lambda src: None))
    quote = segs[-1]
    assert quote.kind == "quote" and quote.header.sent_absent
    assert fixable_fields(quote.header, quote.text) == []


@pytest.mark.parametrize("value", ["없음", "(없음)", "None"])
def test_absent_value_marker(value: str) -> None:
    header = parse_header(f"From: 대리인 On Behalf Of 담당자\nSent: {value}\nTo: reader@example.test")
    assert field_status(header, BODY)["sent"] == "absent_in_source"


@pytest.mark.parametrize("value", ["알 수 없는 시각", "2026-99-99 09:00", ""])
def test_unreadable_value_is_fixable(value: str) -> None:
    header = parse_header(f"From: a@example.test\nSent: {value}\nTo: b@example.test")
    assert field_status(header, BODY)["sent"] == "unreadable"
    assert fixable_fields(header, BODY) == ["sent"]


def test_empty_quote_body_keeps_the_failure() -> None:
    # 12-05 유형 5: 보낸 사람 한 줄만 든 빈 인용은 원인을 모르므로 원본에 없음으로 숨기지 않는다
    header = parse_header("보낸 사람: 가상인 책임")
    assert fixable_fields(header, "") == ["sent", "to"]


def test_field_line_in_quote_body_means_header_was_cut() -> None:
    header = parse_header("보낸 사람: 가상인 <sender@example.test>")
    body = "보낸 날짜: 2026년 8월 18일 화요일 오전 9:27\n받는 사람: 독자\n\n본문"
    assert fixable_fields(header, body) == ["sent", "to"]


def test_field_line_left_at_end_of_previous_part() -> None:
    header = parse_header("보낸 사람: 가상인 <sender@example.test>\n받는 사람: 독자")
    before = "답장 본문입니다.\n\n보낸 날짜: 2026-08-18 09:27"
    assert fixable_fields(header, BODY, before) == ["sent"]


def test_missing_sender_is_never_absent() -> None:
    header = parse_header("보낸 날짜: 2026-08-18 09:27\n받는 사람: reader@example.test\n제목: 시편")
    assert field_status(header, BODY)["sender"] == "unreadable"


def test_unknown_label_in_block_blocks_absent_claim() -> None:
    # 모르는 이름 줄에 보낸 시각이 숨어 있을 수 있다
    header = parse_header("보낸 사람: 가상인 <sender@example.test>\n발송일시: 2026/08/18 09:27")
    assert "sent" in fixable_fields(header, BODY)


def test_wrote_line_has_no_recipients_in_source() -> None:
    header = parse_wrote("2026년 8월 3일 (월) 오전 10:00, 가상인 <sender@example.test>님이 작성:")
    assert field_status(header, BODY) == {"sender": "ok", "sent": "ok", "to": "absent_in_source"}


def test_headerless_quote() -> None:
    assert field_status(None, BODY) == {"sender": "no_header", "sent": "no_header", "to": "no_header"}
    assert fixable_fields(None, BODY) == ["sender", "sent", "to"]


def test_headerless_quote_whose_source_has_no_header_is_absent_in_source() -> None:
    # 2026-12-06 사용자 결정: 서명 경계의 머리 없는 인용(7c)은 원본에도 머리가 없어 원본에 없음이다
    absent = {"sender": "absent_in_source", "sent": "absent_in_source", "to": "absent_in_source"}
    assert field_status(None, BODY, header_absent=True) == absent
    assert fixable_fields(None, BODY, header_absent=True) == []
    assert absent_fields(None, BODY, header_absent=True) == ["sender", "sent", "to"]
