"""머리 블록 항목 순서: 보낸 사람이 첫 줄이 아니어도(보낸 날짜·제목·받는 사람이 먼저) 한 머리로 읽는다."""

from __future__ import annotations

from datetime import datetime

import pytest

from mailmgr.features.ingestion.domain.quote_boundary import split_text
from mailmgr.features.ingestion.domain.quotes import leading_header
from mailmgr.features.ingestion.html import markdown_of, split_html

KO = {
    "from": "보낸 사람: 김민수 <kim@test>",
    "sent": "보낸 날짜: 2026년 11월 9일 월요일 오후 3:38",
    "to": "받는 사람: me@test",
    "subject": "제목: 견적 요청",
}
EN = {
    "from": "From: Kim Minsu <kim@test>",
    "sent": "Sent: Monday, November 9, 2026 3:38 PM",
    "to": "To: me@test",
    "subject": "Subject: 견적 요청",
}
ORDERS = [
    ("sent", "from", "to", "subject"),
    ("subject", "sent", "from", "to"),
    ("to", "from", "sent", "subject"),
    ("sent", "to", "subject", "from"),
    ("from", "sent", "to", "subject"),  # 기존 순서도 그대로
]
WHEN = datetime(2026, 11, 9, 15, 38)


def block(labels: dict[str, str], order: tuple[str, ...]) -> list[str]:
    return [labels[key] for key in order]


def check(header: object) -> None:
    assert header is not None
    assert header.sender_address == "kim@test"  # type: ignore[attr-defined]
    assert header.sent_local == WHEN  # type: ignore[attr-defined]
    assert [p.address for p in header.to] == ["me@test"]  # type: ignore[attr-defined]
    assert header.subject == "견적 요청"  # type: ignore[attr-defined]


@pytest.mark.parametrize("labels", [KO, EN], ids=["ko", "en"])
@pytest.mark.parametrize("order", ORDERS, ids="-".join)
def test_plain_text_header_in_any_order(labels: dict[str, str], order: tuple[str, ...]) -> None:
    lines = block(labels, order)
    segs = split_text("답장 드립니다.\n\n" + "\n".join(lines) + "\n\n인용 본문")
    assert [s.kind for s in segs] == ["new", "quote"]
    assert segs[0].text == "답장 드립니다."  # 머리 줄이 새 본문에 남지 않는다
    check(segs[1].header)
    assert segs[1].text == "인용 본문"


@pytest.mark.parametrize("order", ORDERS, ids="-".join)
def test_angle_quote_and_html_paragraph_header_in_any_order(order: tuple[str, ...]) -> None:
    lines = block(KO, order)
    quoted = split_text("네.\n\n" + "\n".join("> " + line for line in lines) + "\n>\n> 인용 본문")
    assert [s.kind for s in quoted] == ["new", "quote"]
    check(quoted[1].header)
    found = leading_header("\n".join(lines) + "\n\n인용 본문")
    assert found is not None
    check(found[0])
    # Outlook 표시(divRplyFwdMsg 등) 없이 한 문단 안에 줄바꿈으로 쓴 머리
    escaped = "<br>".join(line.replace("<", "&lt;").replace(">", "&gt;") for line in lines)
    segs = split_html(
        f"<p>답장</p><p>{escaped}</p><p>인용 본문</p>", lambda node: markdown_of(node, lambda src: None)
    )
    assert [s.kind for s in segs] == ["new", "quote"]
    check(segs[1].header)


@pytest.mark.parametrize(
    "text",
    [
        # 머리 항목이 셋 미만이거나 보낸 사람이 없으면 본문이다.
        "회의 안내\n\n보낸 날짜: 2026-11-09 15:38\n제목: 견적 요청\n\n본문",
        "회의 안내\n\n받는 사람: me@test\n보낸 사람: kim@test\n\n본문",
        "회의 안내\n\n제목: 견적 요청\n받는 사람: me@test\n참조: you@test\n\n본문",
    ],
)
def test_body_lines_that_look_like_fields_stay_new(text: str) -> None:
    assert [s.kind for s in split_text(text)] == ["new"]


SEPARATORS = ["-----Original Message-----", "-----원본 메시지-----", "_" * 32]
TWO_ORDERS = [("sent", "from", "to", "subject"), ("from", "sent", "to", "subject")]


def test_trailing_original_message_separator_does_not_create_empty_quote() -> None:
    segs = split_text("답장입니다.\n\n------------ Original Message ------------\n\n")
    assert [seg.kind for seg in segs] == ["new"]
    # 뒤에 인용이 없는 구분선은 경계가 아니라 본문 글이다(2026-12-05 v1.3.1 empty_separator, 4b)
    assert segs[0].text == "답장입니다.\n\n------------ Original Message ------------"


def test_original_message_separator_keeps_quote_with_body_and_missing_header() -> None:
    separator = "------------ Original Message ------------"
    segs = split_text(f"답장입니다.\n\n{separator}\n\n예전 본문입니다.")
    assert [seg.kind for seg in segs] == ["new", "quote"]
    assert segs[1].header is not None
    assert segs[1].header.raw == separator
    assert segs[1].text == "예전 본문입니다."


@pytest.mark.parametrize("separator", SEPARATORS)
@pytest.mark.parametrize("order", TWO_ORDERS, ids="-".join)
@pytest.mark.parametrize("gap", ["\n", "\n\n", "\n\n\n"], ids=["no-blank", "blank", "two-blanks"])
def test_header_after_separator_and_blank_lines(separator: str, order: tuple[str, ...], gap: str) -> None:
    # 2026-12-02 사용자 보고: 구분선 뒤 머리가 보낸 사람으로 시작하지 않으면 보낸 시각을 잃었다.
    # 구분선이 따로 문단인 HTML은 글자로 풀면 구분선과 머리 사이에 빈 줄이 생긴다.
    text = "답장 드립니다.\n\n" + separator + gap + "\n".join(block(KO, order)) + "\n\n인용 본문"
    segs = split_text(text)
    assert [s.kind for s in segs] == ["new", "quote"]  # 구분선만 든 빈 인용 조각이 따로 남지 않는다
    assert segs[0].text == "답장 드립니다."
    check(segs[1].header)
    assert segs[1].text == "인용 본문"


def _html(separator: str, lines: list[str], *, each: bool) -> str:
    esc = [line.replace("<", "&lt;").replace(">", "&gt;") for line in lines]
    head = "".join(f"<p>{line}</p>" for line in esc) if each else "<p>" + "<br>".join(esc) + "</p>"
    return f"<p>답장</p><p>{separator}</p>{head}<p>인용 본문</p>"


@pytest.mark.parametrize("separator", SEPARATORS)
@pytest.mark.parametrize("order", TWO_ORDERS, ids="-".join)
@pytest.mark.parametrize("each", [True, False], ids=["p-each", "p-br"])
def test_html_header_after_separator_paragraph(separator: str, order: tuple[str, ...], each: bool) -> None:
    # 머리 줄마다 문단이 따로면(p-each) 머리 줄 사이에도 빈 줄이 생긴다.
    # 밑줄 구분선은 Markdown에서 `\_`가 된다.
    segs = split_html(
        _html(separator, block(KO, order), each=each), lambda node: markdown_of(node, lambda src: None)
    )
    assert [s.kind for s in segs] == ["new", "quote"]
    assert segs[0].text == "답장"
    check(segs[1].header)
    assert segs[1].text == "인용 본문"
