"""HTML 인용 표시 요소가 머리 블록 일부만 감쌀 때, 바로 뒤에 이어진 머리 항목 줄까지 한 머리로 읽는다.

표시 요소(위쪽 테두리 div, divRplyFwdMsg)가 "보낸 사람" 줄만 감싸고 보낸 날짜·받는 사람 줄은
그 뒤 형제 요소에 있으면, 나머지 항목까지 머리글로 읽어야 원본을 찾을 수 있다.
표·중첩 div·문단 등 머리글 전체가 표시 요소 안에 있는 경우는 기존 경로로 처리한다.
"""

from __future__ import annotations

from datetime import datetime

import pytest

from mailmgr.features.ingestion.domain.quotes import missing_fields
from mailmgr.features.ingestion.html import markdown_of, split_html

BORDER = 'style="border:none;border-top:solid #E1E1E1 1.0pt;padding:3.0pt 0cm 0cm 0cm"'
FROM = "<b>보낸 사람:</b> 홍길동 연구원 &lt;sender@x.example&gt;"
REST = [
    "<b>보낸 날짜:</b> Monday, 08 November 2027 14:27:43",
    "<b>받는 사람:</b> 문예시 &lt;recipient@x.example&gt;",
    "<b>참조:</b> 김 &lt;kim@x.example&gt;",
    "<b>제목:</b> RE: Sample Project 진행 상황 공유드립니다.",
]


def split(html: str) -> list:
    return split_html(html, lambda node: markdown_of(node, lambda src: None))


@pytest.mark.parametrize(
    "html",
    [
        f"<p>답장</p><div {BORDER}><p class=MsoNormal>{FROM}</p></div>"
        f"<p class=MsoNormal>{'<br>'.join(REST)}</p><p>원문 본문</p>",
        f"<p>답장</p><div {BORDER}><p>{FROM}</p></div>{''.join(f'<p>{r}</p>' for r in REST)}<p>원문 본문</p>",
        f'<p>답장</p><div id="divRplyFwdMsg">{FROM}</div><div>{"<br>".join(REST)}</div><p>원문 본문</p>',
        # 표시 요소가 앞 두 줄을, 바깥이 나머지를 담은 경우
        f"<p>답장</p><div {BORDER}><p>{FROM}<br>{REST[0]}</p></div>"
        f"<p>{'<br>'.join(REST[1:])}</p><p>원문 본문</p>",
    ],
    ids=["border-p-br", "border-p-each", "divRply", "border-two-lines"],
)
def test_header_lines_after_marker_join_the_header(html: str) -> None:
    segs = split(html)
    assert [s.kind for s in segs] == ["new", "quote"]
    header = segs[1].header
    assert missing_fields(header) == []
    assert header.sender_address == "sender@x.example"
    assert header.sent_local == datetime(2027, 11, 8, 14, 27, 43)
    assert [p.address for p in header.to] == ["recipient@x.example"]
    assert [p.address for p in header.cc] == ["kim@x.example"]
    assert header.subject == "RE: Sample Project 진행 상황 공유드립니다."
    assert segs[1].text == "원문 본문"  # 머리 줄이 인용 본문에 남지 않는다


def test_body_after_complete_marker_header_stays_body() -> None:
    # 이미 있는 항목(제목)으로 시작하는 본문 줄은 다음 머리가 아니라 본문이다.
    complete = "<br>".join([FROM, *REST])
    segs = split(
        f"<p>답장</p><div {BORDER}><p>{complete}</p></div><p>제목: 다음 회의 안건</p><p>원문 본문</p>"
    )
    assert segs[1].header.subject == "RE: Sample Project 진행 상황 공유드립니다."
    assert segs[1].text.startswith("제목: 다음 회의 안건")


def test_partial_marker_header_without_following_fields_is_unchanged() -> None:
    segs = split(f'<p>답장</p><div id="divRplyFwdMsg">{FROM}</div><p>원문 본문</p>')
    assert missing_fields(segs[1].header) == ["sent", "to"]
    assert segs[1].text == "원문 본문"


@pytest.mark.parametrize("prior_quote", [False, True], ids=["after-new-body", "after-previous-quote"])
def test_sender_paragraph_before_outlook_marker_belongs_to_quote(prior_quote: bool) -> None:
    before = "<p>답장 본문</p>"
    if prior_quote:
        earlier_header = "<br>".join([FROM, *REST])
        before += f"<div id=divRplyFwdMsg>{earlier_header}</div><p>앞 인용 본문</p>"

    segs = split(
        before + '<p class="MsoNormal"><span style="font-family:Calibri"><br>\n</span></p>\n'
        '<p class="MsoNormal">\n&nbsp;</p>\n'
        '<p class="MsoNormal">\n<b style="font-family:Calibri">보낸 사람:</b>'
        '<span style="font-family:Calibri"> 차견본 자료지원팀</span></p>\n'
        '<div id="divRplyFwdMsg" dir="ltr">\n<span style="font-family:Calibri">'
        "<b>보낸 날짜:</b> Monday, 8 November\n2027 14:27:43<br>\n"
        "<b>받는 사람:</b> 김견본 &lt;reader@example.test&gt;;\n 이가상 &lt;other@example.test&gt;<br>\n"
        "<b>참조:</b> 박예시 &lt;copy@example.test&gt;<br>\n"
        "<b>제목:</b> 일정 점검</span></div>\n<p>인용 본문</p>"
    )
    assert [seg.kind for seg in segs] == (["new", "quote", "quote"] if prior_quote else ["new", "quote"])
    quote = segs[-1]
    assert missing_fields(quote.header) == []
    assert quote.header.sender_name == "차견본 자료지원팀"
    assert quote.header.sent_local == datetime(2027, 11, 8, 14, 27, 43)
    assert [person.address for person in quote.header.to] == ["reader@example.test", "other@example.test"]
    assert quote.text == "인용 본문"
    assert segs[-2].text.strip() == ("앞 인용 본문" if prior_quote else "답장 본문")


def test_complete_outlook_marker_leaves_preceding_sender_paragraph_in_body() -> None:
    complete = "<br>".join([FROM, *REST])
    segs = split(f"<p>보낸 사람: 별도 표시</p><div id=divRplyFwdMsg>{complete}</div><p>인용 본문</p>")
    assert segs[0].text == "보낸 사람: 별도 표시"
    assert segs[1].header.sender_address == "sender@x.example"


def test_groupware_sender_line_supplies_sent_time() -> None:
    segs = split(
        "<p>답장입니다.</p><p><b>제목</b><b>:</b> RE: 정기 점검<br>"
        '<b>발신</b><b>:</b> "문예시 기술팀" &lt;sender@example.test&gt; (2027-11-08 오전 9:35)<br>'
        "<b>수신</b><b>:</b> 김견본 reader@example.test<br>"
        "<b>참조</b><b>:</b> 이가상 copy1@example.test,박예시 copy2@example.test</p><p>예전 본문입니다.</p>"
    )
    assert [seg.kind for seg in segs] == ["new", "quote"]
    quote = segs[1]
    assert missing_fields(quote.header) == []
    assert quote.header.sender_name == "문예시 기술팀"
    assert quote.header.sender_address == "sender@example.test"
    assert quote.header.sent_local == datetime(2027, 11, 8, 9, 35)
    assert quote.header.subject == "RE: 정기 점검"
    assert quote.text == "예전 본문입니다."


def test_groupware_sender_name_supplies_us_style_time_and_offset() -> None:
    segs = split(
        "<p>답장입니다.</p><p><b>제목</b><b>:</b> 가상 안내<br>"
        "<b>발신</b><b>:</b> 문예시 기술팀 (11/8/2027, 2:27:43 PM GMT+9)<br>"
        "<b>수신</b><b>:</b> 김견본<br><b>참조</b><b>:</b> 이가상, 박예시</p><p>예전 본문입니다.</p>"
    )
    assert [seg.kind for seg in segs] == ["new", "quote"]
    quote = segs[1]
    assert missing_fields(quote.header) == []
    assert quote.header.sender_name == "문예시 기술팀"
    assert quote.header.sender_address is None
    assert quote.header.sent_local == datetime(2027, 11, 8, 14, 27, 43)
    assert quote.header.sent_offset == 540
    assert quote.text == "예전 본문입니다."


OUTLOOK_SPACER = (
    "<div id=divRplyFwdMsg><p class=MsoNormal><span lang=EN-US>&nbsp;<o:p></o:p></span></p></div>"
)


def test_empty_outlook_marker_does_not_split_body() -> None:
    segs = split(
        "<p>일정 안내입니다.</p>"
        f"{OUTLOOK_SPACER}"
        "<p style='margin:0cm'><b><span lang=EN-US>7</span></b><b><span>월 정기 점검입니다.</span></b></p>"
    )
    assert [s.kind for s in segs] == ["new"]
    assert segs[0].text == "일정 안내입니다.\n\n**7****월 정기 점검입니다.**"


def test_empty_outlook_marker_does_not_split_previous_quote() -> None:
    complete = "<br>".join([FROM, *REST])
    segs = split(
        f"<p>답장</p><div id=divRplyFwdMsg>{complete}</div><p>이전 본문</p>"
        f"{OUTLOOK_SPACER}<p>이전 본문의 마지막 문단</p>"
    )
    assert [s.kind for s in segs] == ["new", "quote"]
    assert segs[1].text == "이전 본문\n\n이전 본문의 마지막 문단"


def test_empty_outlook_marker_can_precede_separate_header_paragraphs() -> None:
    rows = "".join(f"<p>{row}</p>" for row in [FROM, *REST])
    segs = split(f"<p>답장</p>{OUTLOOK_SPACER}{rows}<p>원문 본문</p>")
    assert [s.kind for s in segs] == ["new", "quote"]
    assert segs[1].header.sender_address == "sender@x.example"
    assert segs[1].text == "원문 본문"


@pytest.mark.parametrize("gap", ["", '<div align="center"><span><hr></span></div>'], ids=["empty", "rule"])
def test_original_message_separator_does_not_create_empty_quote_before_outlook_header(gap: str) -> None:
    complete = "<br>".join([FROM, *REST])
    segs = split(
        f"<p>새 본문</p><div id=divRplyFwdMsg>{complete}</div><p>앞 인용 본문</p>"
        '<p class="MsoNormal"><span>------------ Original Message ------------</span></p>\n'
        f'{gap}<div id="divRplyFwdMsg"><p>{complete}</p></div><p>뒤 인용 본문</p>'
    )
    assert [seg.kind for seg in segs] == ["new", "quote", "quote"]
    assert [seg.text for seg in segs] == ["새 본문", "앞 인용 본문", "뒤 인용 본문"]
    assert all(seg.header.sender_address == "sender@x.example" for seg in segs[1:])


# Outlook이 HTML 원문을 일정 길이에서 끊어 저장해도 항목 이름과 값의 줄바꿈은 공백으로 읽어야 한다.
WRAP_FIELDS = [
    ("보낸 사람", "김예시 제품R&amp;D담당 예시제품개발팀 &lt;example.kim@x.example&gt;"),
    ("보낸 날짜", "Monday, 29 November 2027 10:24:36"),
    ("받는 사람", "예시품질관리실 &lt;quality@x.example&gt;"),
    ("참조", "김견본 팀장 &lt;kim@x.example&gt;"),
    ("제목", "전달: Sample Project 진행 상황 공유드립니다."),
]
WRAP_CASES = [
    (i, part)
    for i, (label, _) in enumerate(WRAP_FIELDS)
    for part in (("label", "value") if " " in label else ("value",))
]


def _wrapped_rows(index: int, part: str) -> list[str]:
    rows = []
    for i, (label, value) in enumerate(WRAP_FIELDS):
        if i == index and part == "label":
            label = label.replace(" ", "\n", 1)
        if i == index and part == "value":
            value = value.replace(" ", "\n")
        rows.append(f"<b>{label}:</b> {value}")
    return rows


def _assert_full_header(seg) -> None:
    header = seg.header
    assert missing_fields(header) == []
    assert header.sender_name == "김예시 제품R&D담당 예시제품개발팀"
    assert header.sender_address == "example.kim@x.example"
    assert header.sent_local == datetime(2027, 11, 29, 10, 24, 36)
    assert [(p.name, p.address) for p in header.to] == [("예시품질관리실", "quality@x.example")]
    assert [(p.name, p.address) for p in header.cc] == [("김견본 팀장", "kim@x.example")]
    assert header.subject == "전달: Sample Project 진행 상황 공유드립니다."
    assert seg.text == "담당자님, 안녕하십니까."


@pytest.mark.parametrize(("index", "part"), WRAP_CASES)
def test_source_line_wrap_inside_marker_header(index: int, part: str) -> None:
    rows = _wrapped_rows(index, part)
    segs = split(
        f'<p>위</p><hr><div id="divRplyFwdMsg"><span>{"<br>".join(rows)}</span></div>'
        "<div><p>담당자님, 안녕하십니까.</p></div>"
    )
    assert [s.kind for s in segs] == ["new", "quote"]
    _assert_full_header(segs[1])


@pytest.mark.parametrize(("index", "part"), WRAP_CASES)
def test_source_line_wrap_in_header_lines_after_marker(index: int, part: str) -> None:
    # 표시 요소는 보낸 사람 줄만 감싸고, 나머지 머리 줄은 뒤 형제의 `x_divRplyFwdMsg` 안에 있다.
    rows = _wrapped_rows(index, part)
    segs = split(
        f'<p>위</p><hr><div id="divRplyFwdMsg">{rows[0]}</div>'
        f'<div><div><div id="x_divRplyFwdMsg"><span>{"<br>".join(rows[1:])}</span>'
        "<div>&nbsp;</div></div><div><p>담당자님, 안녕하십니까.</p></div></div></div>"
    )
    assert [s.kind for s in segs] == ["new", "quote"]
    _assert_full_header(segs[1])


def test_body_right_after_header_lines_after_marker_stays_body() -> None:
    # 빈 줄이 나오면 머리는 거기까지다. 머리 뒤 본문 첫 문단은 제목에 붙지 않는다.
    segs = split(
        f'<p>답장</p><div id="divRplyFwdMsg">{FROM}</div><div>{"<br>".join(REST)}</div>'
        "<p>원문 본문 첫 줄\n이어진 줄</p>"
    )
    assert segs[1].header.subject == "RE: Sample Project 진행 상황 공유드립니다."
    assert segs[1].text.startswith("원문 본문 첫 줄")


def test_nbsp_in_field_names_inside_marker() -> None:
    # 항목 이름 사이에 줄바꿈 없는 공백이 있어도 주소 없이 적힌 보낸 사람·받는 사람을 읽는다.
    def label(a: str, b: str) -> str:
        parts = (a, "&nbsp;", b, ":")
        return "".join(f"<b><span>{part}</span></b>" for part in parts)

    rows = [
        label("보낸", "사람") + "<span>&nbsp;</span><span>임가상</span><span> Example Lim 팀장</span>",
        label("보낸", "날짜") + "&nbsp;2026년 4월&nbsp; 15일 수요일 오전&nbsp; 09:21:32",
        label("받는", "사람") + "&nbsp;박예시 팀장&nbsp; 예시공정지원팀; 서견본 파트장",
        "<b>참조:</b>&nbsp;문예시&nbsp; Sample Moon 책임자",
        "<b>제목:</b>&nbsp;사무용 기기&nbsp; 정기 점검",
    ]
    segs = split(
        '<p>위</p><hr><div id="divRplyFwdMsg"><p class="MsoNormal">'
        + "<br>".join(rows)
        + "</p></div><p>박예시 팀장님.</p>"
    )
    header = segs[1].header
    assert missing_fields(header) == []
    assert header.sender_name == "임가상 Example Lim 팀장"
    assert header.sent_local == datetime(2026, 4, 15, 9, 21, 32)
    assert [p.name for p in header.to] == ["박예시 팀장 예시공정지원팀", "서견본 파트장"]
    assert [p.name for p in header.cc] == ["문예시 Sample Moon 책임자"]
    assert header.subject == "사무용 기기 정기 점검"
    assert "\xa0" not in header.raw


def test_source_line_wrap_before_gt_in_body_is_not_a_quote() -> None:
    # Outlook이 경로 구분자인 `&gt;` 앞에서 원문을 끊어 저장해도 경로 전체를 본문에 남긴다.
    span = '<span style="font-size:14.0pt;color:#123456">{}</span>'
    crumbs = "".join(
        span.format(t) for t in ("자료실", "\n &gt; ", "월간 보고", "\n &gt; 기술 동향 ", "요약")
    )
    segs = split(f"<p>머리</p><p>{crumbs}</p><p>Vol.02 본문</p>")
    assert [s.kind for s in segs] == ["new"]
    assert "자료실 > 월간 보고 > 기술 동향 요약" in segs[0].text


@pytest.mark.parametrize(
    "wrapper",
    ["<pre>{}</pre>", '<div style="white-space: pre-wrap">{}</div>', "<textarea>{}</textarea>"],
)
def test_visible_line_breaks_are_kept(wrapper: str) -> None:
    segs = split(f"<p>답장</p>{wrapper.format('첫 줄&#10;둘째 줄')}")
    assert "첫 줄\n둘째 줄" in segs[0].text


def test_plain_text_style_quote_with_br_is_still_a_quote() -> None:
    # 줄 앞 `&gt;`가 `<br>` 뒤에 있으면 화면에서도 인용 줄이다.
    segs = split(
        "<div>답장 본문<br><br>On Mon, Nov 30, 2026 at 9:12 AM 김 &lt;kim@x.example&gt; wrote:<br>"
        "&gt; 원래 본문 첫 줄<br>&gt; 둘째 줄</div>"
    )
    assert [s.kind for s in segs] == ["new", "quote"]
    assert segs[1].header.sender_address == "kim@x.example"
    assert segs[1].text == "원래 본문 첫 줄\n둘째 줄"


@pytest.mark.parametrize(
    "html",
    [
        # 문단 앞에 화살표 대용으로 넣은 `>`
        "<p>1) 예시 파일 받기</p><p><span>&nbsp; &nbsp; &nbsp; &nbsp;&gt;&nbsp;</span>"
        '<span style="font-weight: bold;">Sample Plan(Revision)_270402</span></p>'
        "<p>2) 미리 보기에서 확인</p>",
        # 들여쓰기용 blockquote
        '<p>1) 예시 파일 받기</p><blockquote style="margin:0 0 0 40px">'
        "<p>Sample Plan(Revision)_270402</p></blockquote><p>2) 미리 보기에서 확인</p>",
    ],
    ids=["gt-arrow", "indent-blockquote"],
)
def test_bare_gt_lines_in_html_body_stay_body(html: str) -> None:
    segs = split(html)
    assert [s.kind for s in segs] == ["new"]
    assert "Sample Plan(Revision)" in segs[0].text
    assert segs[0].text.index("1)") < segs[0].text.index("Sample Plan") < segs[0].text.index("2)")


def test_gt_lines_with_header_block_in_html_are_still_a_quote() -> None:
    segs = split(
        "<div>답장<br><br>&gt; 보낸 사람: 김 &lt;kim@x.example&gt;<br>&gt; 보낸 날짜: 2026-11-30 09:12<br>"
        "&gt; 받는 사람: 이 &lt;lee@x.example&gt;<br>&gt; 제목: 보고<br>&gt;<br>&gt; 원래 본문</div>"
    )
    assert [s.kind for s in segs] == ["new", "quote"]
    assert segs[1].header.sender_address == "kim@x.example"
    assert segs[1].text == "원래 본문"


def test_bare_gt_lines_in_plain_text_are_still_a_quote() -> None:
    from mailmgr.features.ingestion.domain.quote_boundary import split_text

    segs = split_text("답장\n\n> 원래 본문 첫 줄\n> 둘째 줄")
    assert [s.kind for s in segs] == ["new", "quote"]
