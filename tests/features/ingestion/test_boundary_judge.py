"""HTML 인용 경계 판정 하나(일반화 4단계): 표시 요소마다 따로 두던 예외를 같은 질문으로 판정한다.

"이 후보 근처(앞 문단·안·뒤)에 머리 블록이 있는가?" 머리를 담는 표시 요소(`divRplyFwdMsg`, 위쪽 테두리 div,
`OutlookMessageHeader`)는 머리 근거가 없으면 경계가 아니다(약한 후보). 인용 본문을 담는 표시 요소
(`blockquote type=cite`, `gmail_quote`)는 머리가 없어도 머리 없는 인용이다(강한 후보). 이름·주소는 가상이다.
"""

from __future__ import annotations

from datetime import datetime

import pytest

from mailmgr.features.ingestion.domain.quote_boundary import split_text
from mailmgr.features.ingestion.domain.quotes import missing_fields
from mailmgr.features.ingestion.html import markdown_of, marker_index, marker_offsets, split_html

ROWS = [
    "보낸 사람: 가상인 &lt;sender@example.test&gt;",
    "보낸 날짜: 2026-11-09 15:38",
    "받는 사람: reader@example.test",
    "제목: 견적",
]
SPACERS = {
    "divRplyFwdMsg-empty": "<div id=divRplyFwdMsg><p>&nbsp;<o:p></o:p></p></div>",
    "divRplyFwdMsg-greeting": "<div id=divRplyFwdMsg><p>안녕하세요</p></div>",
    "OutlookMessageHeader-empty": '<div class="OutlookMessageHeader"><p>&nbsp;</p></div>',
    "OutlookMessageHeader-greeting": '<div class="OutlookMessageHeader"><p>안녕하세요</p></div>',
}


def split(html: str) -> list:
    return split_html(html, lambda node: markdown_of(node, lambda src: None))


@pytest.mark.parametrize("spacer", list(SPACERS))
def test_header_container_without_header_evidence_is_not_a_boundary(spacer: str) -> None:
    segs = split(f"<p>회신 드립니다.</p>{SPACERS[spacer]}<p>설명회 일정 회신 부탁드립니다.</p>")
    assert [s.kind for s in segs] == ["new"]
    assert segs[0].text.startswith("회신 드립니다.")
    assert segs[0].text.endswith("설명회 일정 회신 부탁드립니다.")


@pytest.mark.parametrize("spacer", list(SPACERS))
def test_header_container_followed_by_header_block_is_a_boundary(spacer: str) -> None:
    rows = "".join(f"<p>{row}</p>" for row in ROWS)
    segs = split(f"<p>회신 드립니다.</p>{SPACERS[spacer]}{rows}<p>인용 본문</p>")
    assert [s.kind for s in segs] == ["new", "quote"]
    assert missing_fields(segs[1].header) == []
    assert segs[1].text == "인용 본문"


@pytest.mark.parametrize(
    "marker",
    [
        '<blockquote type="cite"><p>인용 본문</p></blockquote>',
        '<div class="gmail_quote"><blockquote class="gmail_quote"><p>인용 본문</p></blockquote></div>',
    ],
    ids=["blockquote-cite", "gmail_quote"],
)
def test_body_container_without_header_stays_a_headerless_quote(marker: str) -> None:
    segs = split(f"<p>회신 드립니다.</p>{marker}")
    assert [s.kind for s in segs] == ["new", "quote"]
    assert "인용 본문" in segs[1].text


@pytest.mark.parametrize(
    "marker",
    ["<div id=divRplyFwdMsg>{}</div>", '<div class="OutlookMessageHeader">{}</div>'],
    ids=["divRplyFwdMsg", "OutlookMessageHeader"],
)
@pytest.mark.parametrize("sibling", ["p", "div"])
def test_sender_paragraph_before_any_header_container_joins_the_header(marker: str, sibling: str) -> None:
    inner = "<br>".join(ROWS[1:])
    segs = split(f"<p>답장 본문</p><{sibling}>{ROWS[0]}</{sibling}>{marker.format(inner)}<p>인용 본문</p>")
    assert [s.kind for s in segs] == ["new", "quote"]
    assert segs[0].text == "답장 본문"
    assert missing_fields(segs[1].header) == []
    assert segs[1].header.sender_address == "sender@example.test"
    assert segs[1].header.sent_local == datetime(2026, 11, 9, 15, 38)
    assert segs[1].text == "인용 본문"


def test_folded_spacer_keeps_diagnostic_offsets_aligned() -> None:
    # 경계가 아닌 후보가 있어도 인용 조각의 표시 요소 번호와 원문 위치 목록이 같은 순서를 쓴다
    head = "<br>".join(ROWS)
    html = (
        f"<p>새 본문</p>{SPACERS['divRplyFwdMsg-empty']}<p>이어진 새 본문</p>"
        f'<div id="divRplyFwdMsg">{head}</div><p>인용 본문</p>'
    )
    segs = split(html)
    assert [s.kind for s in segs] == ["new", "quote"]
    assert "이어진 새 본문" in segs[0].text
    offsets = marker_offsets(html)
    assert offsets is not None
    own = marker_index(segs[1].raw_html)
    assert own is not None and html[offsets[own] :].startswith('<div id="divRplyFwdMsg">보낸')


# v1.3.1 사례 R05·leading_sender 모양: 보낸 사람 문단과 표시 요소 사이에 수평선이나 빈 문단이 낀다
SPLIT_SENDER = (
    "<p><b>보낸 사람</b><b>:</b> 가상인 "
    '&lt;<a href="mailto:sender@example.test">sender@example.test</a>&gt;</p>'
)
SPLIT_REST = (
    "<p><b>보낸 날짜</b><b>:</b> 2026년 8월 18일 화요일 오전 9:27<br><b>받는 사람</b><b>:</b> 독자<br>"
    "<b>참조</b><b>:</b> 참조인<br><b>제목</b><b>:</b> 완충 시편</p>"
)


@pytest.mark.parametrize(
    "gap",
    ["<hr>", "<p>&nbsp;</p>", '<div align="center"><hr></div>', "<p>&nbsp;</p><hr>"],
    ids=["hr", "empty-p", "div-hr", "empty-p-hr"],
)
def test_sender_paragraph_across_rule_or_blank_joins_the_header(gap: str) -> None:
    segs = split(
        f"<p>시편을 캐비닛에 옮겨 두었습니다.</p>{SPLIT_SENDER}{gap}"
        f'<div id="divRplyFwdMsg">{SPLIT_REST}</div><p>인용 본문</p>'
    )
    assert [s.kind for s in segs] == ["new", "quote"]
    assert segs[0].text == "시편을 캐비닛에 옮겨 두었습니다."
    header = segs[1].header
    assert (header.sender_name, header.sender_address) == ("가상인", "sender@example.test")
    assert header.sent_local == datetime(2026, 8, 18, 9, 27)
    assert header.subject == "완충 시편"
    assert segs[1].text == "인용 본문"


def test_sender_paragraph_is_not_taken_across_body_text() -> None:
    segs = split(f'<p>새 본문</p>{SPLIT_SENDER}<p>중간 본문</p><div id="divRplyFwdMsg">{SPLIT_REST}</div>')
    assert "보낸 사람" in segs[0].text  # 본문 글이 낀 앞 문단은 머리가 아니다
    assert segs[-1].header.sender_address is None


# v1.3.1 사례 empty_separator: 뒤에 머리도 인용 본문도 없는 구분선은 경계가 아니라 본문 글이다
@pytest.mark.parametrize(
    "tail",
    ["<p>-----Original Message-----</p><p>&nbsp;</p>", "<p>-----Original Message-----</p>"],
    ids=["with-blank", "last"],
)
def test_trailing_separator_without_quote_stays_in_body(tail: str) -> None:
    segs = split(f"<p>기록 주기를 확인했습니다.</p>{tail}")
    assert [(s.kind, s.text) for s in segs] == [
        ("new", "기록 주기를 확인했습니다.\n\n-----Original Message-----")
    ]


def test_trailing_separator_in_text_body_stays_in_body() -> None:
    segs = split_text("기록 주기를 확인했습니다.\n\n-----Original Message-----\n")
    assert [(s.kind, s.text) for s in segs] == [
        ("new", "기록 주기를 확인했습니다.\n\n-----Original Message-----")
    ]
