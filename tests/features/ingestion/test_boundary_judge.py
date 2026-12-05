"""HTML 인용 경계 판정 하나(일반화 4단계): 표시 요소마다 따로 두던 예외를 같은 질문으로 판정한다.

"이 후보 근처(앞 문단·안·뒤)에 머리 블록이 있는가?" 머리를 담는 표시 요소(`divRplyFwdMsg`, 위쪽 테두리 div,
`OutlookMessageHeader`)는 머리 근거가 없으면 경계가 아니다(약한 후보). 인용 본문을 담는 표시 요소
(`blockquote type=cite`, `gmail_quote`)는 머리가 없어도 머리 없는 인용이다(강한 후보). 이름·주소는 가상이다.
"""

from __future__ import annotations

from datetime import datetime

import pytest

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
