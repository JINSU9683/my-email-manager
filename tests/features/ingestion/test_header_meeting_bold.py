"""회의 일정 항목이 붙은 머리글과 이름·콜론을 따로 굵게 한 머리글(2026-12-05 회사 PC 파싱 실패 진단 파일)."""

from __future__ import annotations

from datetime import datetime

import pytest

from mailmgr.features.ingestion.domain.quote_boundary import split_text
from mailmgr.features.ingestion.domain.quotes import parse_header
from mailmgr.features.ingestion.html import markdown_of, split_html

MEETING = (
    "보낸 사람: 가상인 책임 예시설계팀 <sender@example.test>\n"
    "보낸 날짜: Thursday, 19 November 2026 13:42:17\n"
    "받는 사람: 수신인 팀장 <reader@example.test>; 둘째 <second@example.test>\n"
    "제목: [예시 TF] 점검 회의 공지 (11/26 목 13:10~14:40)\n"
    "날짜: 2026년 11월 26일 목요일 오후 1:10-오후 2:40.\n"
    "위치: Microsoft Teams Meeting"
)


def test_meeting_fields_after_sent_do_not_spoil_sent_date() -> None:
    # 일정의 "날짜:"는 이미 읽은 보낸 날짜와 겹치고, 뒤의 "위치:" 줄이 보낸 날짜 값에 이어 붙었다.
    header = parse_header(MEETING)
    assert header.sent_local == datetime(2026, 11, 19, 13, 42, 17)
    assert header.subject == "[예시 TF] 점검 회의 공지 (11/26 목 13:10~14:40)"


@pytest.mark.parametrize(
    "extra",
    ["위치: 3층 회의실", "Location: Room 3", "Where: Room 3", "When: Thursday, 26 November 2026 1:10 PM"],
)
def test_meeting_location_line_is_not_subject_continuation(extra: str) -> None:
    header = parse_header(
        f"From: Sender <sender@example.test>\nSent: Thursday, 19 November 2026 13:42\n"
        f"To: reader@example.test\nSubject: 점검 회의\n{extra}"
    )
    assert header.subject == "점검 회의"
    assert header.sent_local == datetime(2026, 11, 19, 13, 42)


def test_duplicate_field_continuation_is_dropped() -> None:
    header = parse_header(
        "보낸 사람: a@example.test\n보낸 날짜: 2026-11-19 13:42\n받는 사람: b@example.test\n"
        "날짜: 2026-11-26 오후 1:10\n  이어진 줄"
    )
    assert header.sent_local == datetime(2026, 11, 19, 13, 42)


BOLD_FIELDS = [
    ("제목", "FW: [메일 전달] 예시 사양 검토 요청의 건"),
    ("발신", '"가상인 책임 예시설계팀" &lt;sender@example.test&gt; (2026-01-27 오전 10:05)'),
    ("수신", '"수신인" &lt;reader@example.test&gt;'),
    ("참조", '"셋째" &lt;third@example.test&gt;, "넷째" &lt;fourth@example.test&gt;'),
]


def _check_bold(segs: list) -> None:
    assert [s.kind for s in segs] == ["new", "quote"]
    header = segs[1].header
    assert header is not None
    assert header.sender_address == "sender@example.test"
    assert header.sent_local == datetime(2026, 1, 27, 10, 5)
    assert [p.address for p in header.to] == ["reader@example.test"]
    assert header.subject == "FW: [메일 전달] 예시 사양 검토 요청의 건"
    assert segs[1].text.strip() == "인용 본문"


def test_html_header_with_name_and_colon_bolded_separately() -> None:
    # <b>제목</b><b>: </b>값 → Markdown "**제목** **:** 값"
    head = "".join(
        f"<p><b><span>{name}</span></b><b><span>: </span></b><span>{value}</span></p>"
        for name, value in BOLD_FIELDS
    )
    html = f"<p>답장</p><p><span>----- 원본 메시지 -----</span></p>{head}<p>인용 본문</p>"
    _check_bold(split_html(html, lambda node: markdown_of(node, lambda src: None)))


def test_text_header_with_name_and_colon_bolded_separately() -> None:
    lines = [
        f"**{name}** **:** {value.replace('&lt;', '<').replace('&gt;', '>')}" for name, value in BOLD_FIELDS
    ]
    _check_bold(split_text("답장\n\n----- 원본 메시지 -----\n\n" + "\n\n".join(lines) + "\n\n인용 본문"))


def _gmail(attr: str, body: str) -> str:
    return (
        '<div class="gmail_quote gmail_quote_container">'
        f'<div dir="ltr" class="gmail_attr">{attr}</div>'
        f'<blockquote class="gmail_quote"><div dir="ltr">{body}</div></blockquote></div>'
    )


def test_gmail_forwarded_header_keeps_line_breaks() -> None:
    # Gmail 전달 머리글은 gmail_attr 안에 <br>로 항목을 나눈다.
    # 공백 하나로 이으면 한 줄이 되어 세 항목을 모두 잃었다.
    attr = (
        "---------- Forwarded message ---------<br>"
        '보낸사람: <strong class="gmail_sendername" dir="auto">가상인/예시학부</strong> '
        '<span dir="auto">&lt;<a href="mailto:sender@example.test">sender@example.test</a>&gt;</span><br>'
        "Date: 2026년 10월 13일 (화) 오전 11:37<br>Subject: Re: 예시 과제 제안서<br>"
        'To: 수신인 책임 &lt;<a href="mailto:reader@example.test">reader@example.test</a>&gt;<br>'
    )
    segs = split_html(
        "<div>전달합니다.</div>" + _gmail(attr, "제안서 보냅니다."), lambda n: markdown_of(n, lambda s: None)
    )
    assert [s.kind for s in segs] == ["new", "quote"]
    header = segs[1].header
    assert header is not None
    assert (header.sender_name, header.sender_address) == ("가상인/예시학부", "sender@example.test")
    assert header.sent_local == datetime(2026, 10, 13, 11, 37)
    assert [p.address for p in header.to] == ["reader@example.test"]
    assert header.subject == "Re: 예시 과제 제안서"


def test_gmail_wrote_attr_still_reads() -> None:
    attr = (
        "2026년 10월 13일 (화) 오후 7:30, 가상인 "
        '&lt;<a href="mailto:sender@example.test">sender@example.test</a>&gt;님이 작성:<br>'
    )
    segs = split_html("<div>답장</div>" + _gmail(attr, "이전 글"), lambda n: markdown_of(n, lambda s: None))
    header = segs[1].header
    assert header is not None
    assert header.sender_address == "sender@example.test"
    assert header.sent_local == datetime(2026, 10, 13, 19, 30)


def test_outlook_reply_marker_with_body_text_only_is_not_a_boundary() -> None:
    # divRplyFwdMsg 안에 머리 항목 없이 인사말만 있고 뒤에도 머리가 없으면 머리 없는 인용으로 자르지 않는다.
    html = (
        "<p>회신 드립니다.</p>"
        "<div id=divRplyFwdMsg><p class=MsoNormal><span>안녕하세요</span><o:p></o:p></p></div>"
        "<p style='margin:0cm'><span>예시팀 가상인 책임입니다.</span></p>"
        "<p style='margin:0cm'><span>설명회 일정 회신 부탁드립니다.</span></p>"
    )
    segs = split_html(html, lambda n: markdown_of(n, lambda s: None))
    assert [s.kind for s in segs] == ["new"]
    assert "안녕하세요" in segs[0].text
    assert "설명회 일정 회신 부탁드립니다." in segs[0].text


def test_outlook_reply_marker_with_greeting_before_header_still_splits() -> None:
    html = (
        "<p>회신 드립니다.</p><div id=divRplyFwdMsg><p>안녕하세요</p></div>"
        "<p>보낸 사람: 가상인 &lt;sender@example.test&gt;<br>보낸 날짜: 2026-11-09 15:38<br>"
        "받는 사람: reader@example.test<br>제목: 견적</p><p>인용 본문</p>"
    )
    segs = split_html(html, lambda n: markdown_of(n, lambda s: None))
    assert [s.kind for s in segs][-1] == "quote"
    assert segs[-1].header is not None and segs[-1].header.sender_address == "sender@example.test"


def test_outlook_reply_marker_with_wrote_line_still_splits() -> None:
    html = (
        "<p>회신</p><div id=divRplyFwdMsg>"
        "<p>2026년 8월 3일 (월) 오전 10:00, 가상인 &lt;sender@example.test&gt;님이 작성:</p></div>"
        "<p>이전 본문</p>"
    )
    segs = split_html(html, lambda n: markdown_of(n, lambda s: None))
    assert [s.kind for s in segs] == ["new", "quote"]
    assert segs[1].header is not None and segs[1].header.sender_address == "sender@example.test"
