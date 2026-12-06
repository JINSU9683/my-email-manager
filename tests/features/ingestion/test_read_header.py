"""머리 블록 찾기 하나(일반화 2단계): 어느 경로로 들어와도 빈 줄·이어진 줄·겹친 항목·끊긴 이름 규칙이 같다."""

from __future__ import annotations

from datetime import datetime

import pytest

from mailmgr.features.ingestion.domain.quote_boundary import split_text
from mailmgr.features.ingestion.domain.quotes import read_header
from mailmgr.features.ingestion.html import markdown_of, split_html

HEAD = [
    "보낸 사람: 가상인 <sender@example.test>",
    "보낸 날짜: 2026년 11월 9일 월요일 오후 3:38",
    "받는 사람: reader@example.test",
    "제목: 견적 요청",
]
WHEN = datetime(2026, 11, 9, 15, 38)


def split(html: str) -> list:
    return split_html(html, lambda node: markdown_of(node, lambda src: None))


def _esc(line: str) -> str:
    return line.replace("<", "&lt;").replace(">", "&gt;")


def test_start_context_needs_lines_without_blanks() -> None:
    lines = ["본문", *HEAD, "", "인용"]
    block = read_header(lines, 1)
    assert block is not None
    assert (block.start, block.end) == (1, 5)
    assert block.keys == {"from", "sent", "to", "subject"}
    spaced = ["본문", HEAD[0], "", *HEAD[1:]]
    assert read_header(spaced, 1) is None  # 근거 없는 자리에서는 빈 줄을 건너뛰지 않는다


def test_quote_context_skips_blanks_and_forward_line() -> None:
    lines = ["", "전달된 메일:", "", HEAD[0], "", HEAD[1], "", *HEAD[2:], "", "인용 본문"]
    block = read_header(lines, 0, context="quote")
    assert block is not None
    assert block.lines == tuple(HEAD)
    assert lines[block.end :] == ["", "인용 본문"]


def test_header_must_start_with_known_item() -> None:
    assert read_header(["범주: 빨강", *HEAD], 0) is None
    assert read_header(["Bcc: x@example.test", *HEAD], 0) is None
    assert read_header(HEAD[:2], 0) is None  # 세 항목 미만


def test_continue_context_adds_only_missing_items() -> None:
    lines = ["", *HEAD[1:], "", "본문"]
    block = read_header(lines, 0, context="continue", after=HEAD[:1])
    assert block is not None and block.lines == tuple(HEAD[1:])
    # 이미 있는 항목으로 시작하면 이어진 머리가 아니다
    assert read_header(["제목: 다음 안건", "본문"], 0, context="continue", after=HEAD) is None


@pytest.mark.parametrize("context", ["start", "quote"])
def test_split_label_lines_are_joined_in_every_context(context: str) -> None:
    lines = [HEAD[0], HEAD[1], "받는", "사람: reader@example.test", HEAD[3]]
    block = read_header(lines, 0, context=context)
    assert block is not None
    assert block.lines[2] == "받는 사람: reader@example.test"
    assert block.end == 5


@pytest.mark.parametrize("context", ["start", "quote"])
def test_duplicate_item_continuation_is_dropped_in_every_context(context: str) -> None:
    lines = [*HEAD, "날짜: 2026년 11월 26일", "    오후 1:10", "", "본문"]
    block = read_header(lines, 0, context=context)
    assert block is not None and block.end == 6


def test_gt_quote_with_blank_lines_between_items() -> None:
    quoted = "\n>\n".join(f"> {line}" for line in HEAD)
    segs = split_text(f"답장\n\n{quoted}\n>\n> 인용 본문")
    assert [s.kind for s in segs] == ["new", "quote"]
    assert segs[1].header is not None and segs[1].header.sent_local == WHEN
    assert segs[1].text == "인용 본문"


def test_wrapped_subject_after_separator_with_item_paragraphs() -> None:
    paragraphs = "".join(f"<p>{_esc(line)}</p>" for line in HEAD[:3])
    html = (
        f"<p>답장</p><p>-----Original Message-----</p>{paragraphs}"
        "<p>제목: 견적 요청 건<br>(2차 수정본)</p><p>인용 본문</p>"
    )
    segs = split(html)
    assert segs[1].header is not None
    assert segs[1].header.subject == "견적 요청 건 (2차 수정본)"
    assert segs[1].text == "인용 본문"


def test_split_label_after_separator_text() -> None:
    text = "답장\n\n-----Original Message-----\n" + "\n".join(
        [HEAD[0], "보낸", "날짜: 2026년 11월 9일 월요일 오후 3:38", *HEAD[2:]]
    )
    segs = split_text(text + "\n\n인용 본문")
    assert segs[1].header is not None and segs[1].header.sent_local == WHEN
    assert segs[1].text == "인용 본문"
