from __future__ import annotations

from datetime import datetime

from mailmgr.features.ingestion.domain.quotes import (
    interleaved_lines,
    normalize_subject,
    parse_date,
    parse_header,
    split_text,
)
from mailmgr.features.ingestion.domain.threads import (
    conversation_key,
    opens_conversation,
    parent_index,
    references,
)


def test_parse_korean_and_english_headers() -> None:
    h = parse_header(
        "보낸 사람: 박지훈 <JIHOON.park@example.test>\n보낸 날짜: 2026년 3월 3일 화요일 오후 2:02\n"
        "받는 사람: 한승우 <a@example.test>\n제목: FW: 시험 일정"
    )
    assert (h.sender_name, h.sender_address, h.subject) == (
        "박지훈",
        "jihoon.park@example.test",
        "FW: 시험 일정",
    )
    assert h.sent_local == datetime(2026, 3, 3, 14, 2)
    e = parse_header("From: Kim <kim@example.test>\nSent: Tuesday, March 3, 2026 9:12 AM\nTo: x\nSubject: Hi")
    assert e.sent_local == datetime(2026, 3, 3, 9, 12)
    assert parse_date("2026년 3월 3일 화요일 오전 12:05") == datetime(2026, 3, 3, 0, 5)
    assert parse_date("2026-03-03 (화) 14:32") == datetime(2026, 3, 3, 14, 32)


def test_split_text_korean_header_blocks_and_angle_quotes() -> None:
    text = (
        "확인했습니다.\n\n보낸 사람: 박지훈 <p@example.test>\n보낸 날짜: 2026년 3월 3일 화요일 오전 10:05\n"
        "받는 사람: 김도윤 <k@example.test>\n제목: RE: 일정\n\n원래 내용\n"
        "-----Original Message-----\nFrom: A <a@example.test>\nSent: 2026-03-02 09:00\nTo: B\nSubject: "
        "일정\n\n첫 메일"
    )
    segs = split_text(text)
    assert [s.kind for s in segs] == ["new", "quote", "quote"]
    assert segs[0].text == "확인했습니다."
    assert segs[1].header is not None and segs[1].header.sender_address == "p@example.test"
    assert segs[2].text.strip() == "첫 메일"
    angle = split_text("좋습니다.\nOn Mon, Kim wrote:\n> 원문 1\n> 원문 2")
    assert [s.kind for s in angle] == ["new", "quote"]
    assert angle[1].text == "원문 1\n원문 2"
    # "보낸 사람:"이라는 글자만 있는 본문은 머리 블록이 아니다
    assert [s.kind for s in split_text("보낸 사람: 저입니다. 확인 부탁드립니다.")] == ["new"]


def test_interleaved_lines_ignore_formatting_differences() -> None:
    original = '•\t냉각 하우징: 변경 가능\n자료("https://x.example/a.pdf")입니다.\nR_G(on) 2.2Ω'
    quote = "- 냉각 하우징: 변경 가능\n자료입니다.\n→ 이 부분은 다음 주에 다시 보겠습니다.\nR\\_G(on) 2.2Ω"
    assert interleaved_lines(quote, original) == [(2, 3)]


def test_merged_quote_header_is_not_an_interleaved_reply() -> None:
    original = "| Header |\n|---|\n| a | b | c |"
    quoted = "| Header | Header | Header |\n|---|---|---|\n| a | b | c |"
    assert interleaved_lines(quoted, original) == []
    assert interleaved_lines(quoted + "\n추가 회신입니다.", original) == [(3, 4)]


def test_subject_and_thread_keys() -> None:
    assert normalize_subject("RE: FW: 회신: 시험  일정") == "시험 일정"
    root = "01" + "01dcaaa25a" + "ab" * 16
    assert conversation_key(root + "0000000001") == "ab" * 16  # 머리의 GUID 부분
    # 같은 GUID로 다시 연 대화(시각만 다르다)는 같은 대화 키다
    assert conversation_key("01" + "01dcc0a2b6" + "ab" * 16) == conversation_key(root)
    assert opens_conversation(root) and not opens_conversation(root + "0000000001")
    assert parent_index(root) is None
    assert parent_index(root + "0000000001") == root
    assert references("<a@x> <b@x>") == ["<a@x>", "<b@x>"]


def test_list_numbers_are_not_doubled() -> None:
    from mailmgr.features.ingestion.html import markdown_of, split_html

    html = (
        "<ol><li class=MsoListParagraph>1.\t열저항 확인</li><li>2.\t납기 현황</li></ol>"
        "<ul><li>•\t항목</li></ul>"
    )
    md = split_html(html, lambda n: markdown_of(n, lambda s: None))[0].text
    assert "1. 1." not in md and "1. 열저항 확인" in md and "2. 납기 현황" in md and "- 항목" in md
    assert interleaved_lines("1. 1. 열저항 확인", "1.\t열저항 확인") == []


def test_pure_rtf_links_and_lists_match_html_conversion() -> None:
    from mailmgr.features.ingestion.body import _pure_rtf

    rtf = (
        rb'{\rtf1\ansi\ansicpg949 {\field{\*\fldinst{HYPERLINK "https://x.example/a"}}'
        rb"{\fldrslt{DR folder}}}\par \u8226?\tab item\par 1.\tab first\par}"
    )
    text = _pure_rtf(rtf).text
    assert "https://" not in text and "DR folder" in text
    assert "- item" in text and "1. first" in text
