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
