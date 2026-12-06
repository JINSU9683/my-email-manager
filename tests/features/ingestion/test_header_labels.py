"""머리 줄 읽기(일반화 1단계): Markdown 꾸밈을 벗기고, 머리 블록 안의 모르는 `이름:` 줄은 경계로 본다."""

from __future__ import annotations

from datetime import datetime

import pytest

from mailmgr.features.ingestion.domain.quote_boundary import split_text
from mailmgr.features.ingestion.domain.quote_labels import read_label
from mailmgr.features.ingestion.domain.quotes import parse_header
from mailmgr.features.ingestion.html import markdown_of, split_html

HEAD = [
    "보낸 사람: 가상인 <sender@example.test>",
    "보낸 날짜: 2026년 11월 9일 월요일 오후 3:38",
    "받는 사람: reader@example.test",
    "제목: 견적 요청",
]
WHEN = datetime(2026, 11, 9, 15, 38)


@pytest.mark.parametrize(
    ("line", "key", "value"),
    [
        ("보낸 사람: 가상인", "from", "가상인"),
        ("**보낸 사람:** 가상인", "from", "가상인"),
        ("**보낸 사람** **:** 가상인", "from", "가상인"),
        ("__From__: Kim", "from", "Kim"),
        ("제목(Subject): 견적", "subject", "견적"),
        ("Bcc: someone@example.test", "ignored", "someone@example.test"),
        ("위치: 3층 회의실", "unknown", "3층 회의실"),
        ("**범주:** 빨강", "unknown", "빨강"),
        ("보안 등급: 사내", "unknown", "사내"),
        ("Categories: Red", "unknown", "Red"),
    ],
)
def test_read_label(line: str, key: str, value: str) -> None:
    label = read_label(line)
    assert label is not None
    assert (label.key, label.value) == (key, value)


@pytest.mark.parametrize(
    "line",
    [
        "RE: 견적 요청",  # 제목이 다음 줄로 이어진 값
        "FW: 견적",
        "https://example.test/page",
        "10:30 회의",
        "안녕하세요 가상인 책임님, 아래 내용을 확인해 주시기 바랍니다: 첨부 참고",  # 이름이 너무 길다
        "",
    ],
)
def test_not_a_label(line: str) -> None:
    label = read_label(line)
    assert label is None or label.key != "unknown"


@pytest.mark.parametrize("extra", ["범주: 빨강", "보안 등급: 사내", "Categories: Red", "회의 ID: 123 456"])
def test_unknown_label_in_header_is_boundary(extra: str) -> None:
    # 모르는 항목은 앞 항목(제목)에 붙지 않고, 머리 블록에 함께 들어간다(본문으로 새지 않는다).
    for lines in ([*HEAD, extra], [*HEAD[:2], extra, *HEAD[2:]]):
        segs = split_text("답장입니다.\n\n" + "\n".join(lines) + "\n\n인용 본문")
        assert [s.kind for s in segs] == ["new", "quote"]
        header = segs[1].header
        assert header is not None
        assert header.subject == "견적 요청"
        assert header.sent_local == WHEN
        assert segs[1].text == "인용 본문"


def test_unknown_label_cannot_start_a_header() -> None:
    segs = split_text("범주: 빨강\n보낸 날짜: 2026-11-09 15:38\n제목: 견적\n\n본문")
    assert [s.kind for s in segs] == ["new"]


def test_body_label_line_after_header_without_blank_is_not_swallowed() -> None:
    # 머리 바로 뒤(빈 줄 없음)에 본문 문장이 "참고:"로 시작하고 다음 줄도 본문이면 머리에 넣지 않는다.
    text = "\n".join(HEAD[:3]) + "\n참고: 자료는 첨부와 같습니다.\n둘째 줄 본문입니다."
    header = parse_header("\n".join(HEAD[:3]))
    assert header.sender_address == "sender@example.test"
    segs = split_text("답장\n\n" + text)
    assert segs[-1].kind == "quote"
    assert "둘째 줄 본문입니다." in segs[-1].text


def test_meeting_items_no_longer_need_a_word_list() -> None:
    header = parse_header(
        "\n".join(HEAD) + "\n날짜: 2026년 11월 26일 오후 1:10\n장소: 본관 3층\n주최: 가상팀"
    )
    assert header.subject == "견적 요청"
    assert header.sent_local == WHEN


def test_html_header_with_unknown_label_line() -> None:
    lines = [line.replace("<", "&lt;").replace(">", "&gt;") for line in HEAD]
    head = "<br>".join(lines) + "<br><b>범주:</b> 빨강"
    html = f"<p>답장</p><p>-----Original Message-----</p><p>{head}</p><p>인용 본문</p>"
    segs = split_html(html, lambda node: markdown_of(node, lambda src: None))
    assert [s.kind for s in segs] == ["new", "quote"]
    assert segs[1].header is not None and segs[1].header.subject == "견적 요청"
    assert segs[1].text == "인용 본문"


def test_label_paragraph_after_spaced_header_stays_body() -> None:
    # 항목마다 문단인 머리 뒤의 따로 떨어진 `이름:` 문단은 본문일 수 있어 머리로 먹지 않는다.
    paragraphs = "".join(f"<p>{line.replace('<', '&lt;').replace('>', '&gt;')}</p>" for line in HEAD)
    html = (
        f"<p>답장</p><p>-----Original Message-----</p>{paragraphs}"
        "<p>요청사항: 회신 바랍니다</p><p>인용 본문</p>"
    )
    segs = split_html(html, lambda node: markdown_of(node, lambda src: None))
    assert segs[1].header is not None and segs[1].header.subject == "견적 요청"
    assert "요청사항: 회신 바랍니다" in segs[1].text
