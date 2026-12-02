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
