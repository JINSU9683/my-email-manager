"""HTML 인용 표시 요소가 머리 블록 일부만 감쌀 때, 바로 뒤에 이어진 머리 항목 줄까지 한 머리로 읽는다.

2026-12-02 회사 PC: 머리글에 "보낸 사람" 한 줄만 남고 보낸 날짜·받는 사람 줄이 인용 본문으로 들어가
원본을 찾지 못했다. 표시 요소(위쪽 테두리 div, divRplyFwdMsg)가 첫 줄만 감싸고 나머지 머리 줄은 그 뒤
형제 요소에 있는 구조에서만 같은 결과가 난다(표·중첩 div·문단마다 한 줄은 표시 요소 안이면 이미 읽었다).
"""

from __future__ import annotations

from datetime import datetime

import pytest

from mailmgr.features.ingestion.domain.quotes import missing_fields
from mailmgr.features.ingestion.html import markdown_of, split_html

BORDER = 'style="border:none;border-top:solid #E1E1E1 1.0pt;padding:3.0pt 0cm 0cm 0cm"'
FROM = "<b>보낸 사람:</b> 진원석 연구원 &lt;stone@x.example&gt;"
REST = [
    "<b>보낸 날짜:</b> Monday, 09 November 2026 15:38:56",
    "<b>받는 사람:</b> 문상훈 &lt;moon@x.example&gt;",
    "<b>참조:</b> 김 &lt;kim@x.example&gt;",
    "<b>제목:</b> RE: Agent Operating System 개발 보고드립니다.",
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
    assert header.sender_address == "stone@x.example"
    assert header.sent_local == datetime(2026, 11, 9, 15, 38, 56)
    assert [p.address for p in header.to] == ["moon@x.example"]
    assert [p.address for p in header.cc] == ["kim@x.example"]
    assert header.subject == "RE: Agent Operating System 개발 보고드립니다."
    assert segs[1].text == "원문 본문"  # 머리 줄이 인용 본문에 남지 않는다


def test_body_after_complete_marker_header_stays_body() -> None:
    # 이미 있는 항목(제목)으로 시작하는 본문 줄은 다음 머리가 아니라 본문이다.
    complete = "<br>".join([FROM, *REST])
    segs = split(
        f"<p>답장</p><div {BORDER}><p>{complete}</p></div><p>제목: 다음 회의 안건</p><p>원문 본문</p>"
    )
    assert segs[1].header.subject == "RE: Agent Operating System 개발 보고드립니다."
    assert segs[1].text.startswith("제목: 다음 회의 안건")


def test_partial_marker_header_without_following_fields_is_unchanged() -> None:
    segs = split(f'<p>답장</p><div id="divRplyFwdMsg">{FROM}</div><p>원문 본문</p>')
    assert missing_fields(segs[1].header) == ["sent", "to"]
    assert segs[1].text == "원문 본문"


# 2026-12-02 회사 PC: Outlook HTML은 원문을 일정 길이에서 공백 자리 등으로 끊어 저장한다. 브라우저에서는
# 공백으로 보이지만, 끊긴 자리가 항목 이름이나 값 안이면 보낸 사람·보낸 시각을 잃었다.
WRAP_FIELDS = [
    ("보낸 사람", "권여현 글로벌R&amp;D마스터 전동화시스템설계팀 &lt;ty@x.example&gt;"),
    ("보낸 날짜", "Monday, 30 November 2026 11:18:25"),
    ("받는 사람", "전동화구동설계실 &lt;room@x.example&gt;"),
    ("참조", "김태우 팀장 &lt;kim@x.example&gt;"),
    ("제목", "전달: Agent Operating System 개발 보고드립니다."),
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
    assert header.sender_name == "권여현 글로벌R&D마스터 전동화시스템설계팀"
    assert header.sender_address == "ty@x.example"
    assert header.sent_local == datetime(2026, 11, 30, 11, 18, 25)
    assert [(p.name, p.address) for p in header.to] == [("전동화구동설계실", "room@x.example")]
    assert [(p.name, p.address) for p in header.cc] == [("김태우 팀장", "kim@x.example")]
    assert header.subject == "전달: Agent Operating System 개발 보고드립니다."
    assert seg.text == "상무님, 안녕하십니까."


@pytest.mark.parametrize(("index", "part"), WRAP_CASES)
def test_source_line_wrap_inside_marker_header(index: int, part: str) -> None:
    rows = _wrapped_rows(index, part)
    segs = split(
        f'<p>위</p><hr><div id="divRplyFwdMsg"><span>{"<br>".join(rows)}</span></div>'
        "<div><p>상무님, 안녕하십니까.</p></div>"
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
        "<div>&nbsp;</div></div><div><p>상무님, 안녕하십니까.</p></div></div></div>"
    )
    assert [s.kind for s in segs] == ["new", "quote"]
    _assert_full_header(segs[1])


def test_body_right_after_header_lines_after_marker_stays_body() -> None:
    # 빈 줄이 나오면 머리는 거기까지다. 머리 뒤 본문 첫 문단은 제목에 붙지 않는다.
    segs = split(
        f'<p>답장</p><div id="divRplyFwdMsg">{FROM}</div><div>{"<br>".join(REST)}</div>'
        "<p>원문 본문 첫 줄\n이어진 줄</p>"
    )
    assert segs[1].header.subject == "RE: Agent Operating System 개발 보고드립니다."
    assert segs[1].text.startswith("원문 본문 첫 줄")


def test_nbsp_in_field_names_inside_marker() -> None:
    # 2026-12-02 회사 PC 진단 파일: Outlook이 "보낸&nbsp;사람:"처럼 항목 이름 사이에 줄바꿈 없는 공백을 넣고,
    # 사내 메일이라 주소 없이 이름만 있으면 보낸 사람·받는 사람을 잃었다.
    def label(a: str, b: str) -> str:
        parts = (a, "&nbsp;", b, ":")
        return "".join(f"<b><span>{part}</span></b>" for part in parts)

    rows = [
        label("보낸", "사람") + "<span>&nbsp;</span><span>임진승</span><span> JinSeung Lim 팀장</span>",
        label("보낸", "날짜") + "&nbsp;2026년 10월&nbsp; 14일 수요일 오전&nbsp; 10:42:41",
        label("받는", "사람") + "&nbsp;박찬우 팀장&nbsp; PE시스템생기팀; 서영진 파트장",
        "<b>참조:</b>&nbsp;문상훈&nbsp; Sanghoon Moon 상무",
        "<b>제목:</b>&nbsp;상용 전기버스&nbsp; PE 라인 점검",
    ]
    segs = split(
        '<p>위</p><hr><div id="divRplyFwdMsg"><p class="MsoNormal">'
        + "<br>".join(rows)
        + "</p></div><p>박찬우 팀장님.</p>"
    )
    header = segs[1].header
    assert missing_fields(header) == []
    assert header.sender_name == "임진승 JinSeung Lim 팀장"
    assert header.sent_local == datetime(2026, 10, 14, 10, 42, 41)
    assert [p.name for p in header.to] == ["박찬우 팀장 PE시스템생기팀", "서영진 파트장"]
    assert [p.name for p in header.cc] == ["문상훈 Sanghoon Moon 상무"]
    assert header.subject == "상용 전기버스 PE 라인 점검"
    assert "\xa0" not in header.raw


def test_source_line_wrap_before_gt_in_body_is_not_a_quote() -> None:
    # 2026-12-02 회사 PC 진단 파일: 뉴스레터 경로 표시 "IPTx > IP Intelligence Report > 신기술 특허 Brief"에서
    # Outlook이 `&gt;` 앞에서 원문을 끊어 저장해 `>` 줄이 생기고 머리 없는 인용으로 잘렸다.
    span = '<span style="font-size:14.0pt;color:#002C5F">{}</span>'
    crumbs = "".join(
        span.format(t)
        for t in ("IPTx", "\n &gt; ", "IP Intelligence Report", "\n &gt; 신기술 특허 ", "Brief")
    )
    segs = split(f"<p>머리</p><p>{crumbs}</p><p>Vol.13 본문</p>")
    assert [s.kind for s in segs] == ["new"]
    assert "IPTx > IP Intelligence Report > 신기술 특허 Brief" in segs[0].text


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
        # 2026-12-02 회사 PC 결재 알림: 작성자가 문단 앞에 화살표 대용으로 넣은 `>`
        "<p>1) 엑셀파일 다운로드</p><p><span>&nbsp; &nbsp; &nbsp; &nbsp;&gt;&nbsp;</span>"
        '<span style="font-weight: bold;">MI Demand Outlook(Milestone)_261127</span></p>'
        "<p>2) 대시보드에서 확인</p>",
        # 들여쓰기용 blockquote
        '<p>1) 엑셀파일 다운로드</p><blockquote style="margin:0 0 0 40px">'
        "<p>MI Demand Outlook(Milestone)_261127</p></blockquote><p>2) 대시보드에서 확인</p>",
    ],
    ids=["gt-arrow", "indent-blockquote"],
)
def test_bare_gt_lines_in_html_body_stay_body(html: str) -> None:
    segs = split(html)
    assert [s.kind for s in segs] == ["new"]
    assert "MI Demand Outlook(Milestone)" in segs[0].text
    assert segs[0].text.index("1)") < segs[0].text.index("MI Demand") < segs[0].text.index("2)")


def test_gt_lines_with_header_block_in_html_are_still_a_quote() -> None:
    segs = split(
        "<div>답장<br><br>&gt; 보낸 사람: 김 &lt;kim@x.example&gt;<br>&gt; 보낸 날짜: 2026-11-30 09:12<br>"
        "&gt; 받는 사람: 이 &lt;lee@x.example&gt;<br>&gt; 제목: 보고<br>&gt;<br>&gt; 원래 본문</div>"
    )
    assert [s.kind for s in segs] == ["new", "quote"]
    assert segs[1].header.sender_address == "kim@x.example"
    assert segs[1].text == "원래 본문"


def test_bare_gt_lines_in_plain_text_are_still_a_quote() -> None:
    from mailmgr.features.ingestion.domain.quotes import split_text

    segs = split_text("답장\n\n> 원래 본문 첫 줄\n> 둘째 줄")
    assert [s.kind for s in segs] == ["new", "quote"]
