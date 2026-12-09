from __future__ import annotations

from datetime import datetime

import pytest

from mailmgr.features.ingestion.domain.quote_boundary import split_text
from mailmgr.features.ingestion.domain.quotes import (
    interleaved_lines,
    normalize_subject,
    parse_date,
    parse_header,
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


def test_gmail_and_apple_header_dates() -> None:
    # v1.2 파일럿 e2e(2026-11-26)에서 읽지 못한 머리글 날짜 모양
    assert parse_date("August 7, 2026 at 4:50:00 PM GMT+9") == datetime(2026, 8, 7, 16, 50)
    assert parse_date("2026년 8월 3일 (월) 오전 10:00") == datetime(2026, 8, 3, 10, 0)
    assert parse_date("Fri, Aug 14, 2026 at 4:50 PM") == datetime(2026, 8, 14, 16, 50)
    assert parse_date("Tuesday, August 11, 2026 4:50:00 PM") == datetime(2026, 8, 11, 16, 50)


def test_day_month_year_header_dates_with_seconds() -> None:
    # 일·월·년 순서에 초가 포함된 머리글 날짜를 읽는다.
    assert parse_date("Wednesday, 08 April 2026 10:22:37") == datetime(2026, 4, 8, 10, 22, 37)
    assert parse_date("Tuesday, 14 April 2026 12:34:56") == datetime(2026, 4, 14, 12, 34, 56)
    assert parse_date("08 April 2026 10:22:37") == datetime(2026, 4, 8, 10, 22, 37)
    assert parse_date("Friday, Aug 14, 2026 at 4:50 PM") == datetime(2026, 8, 14, 16, 50)
    e = parse_header(
        "From: Kim <kim@example.test>\nSent: Wednesday, 08 April 2026 10:22:37\nTo: x\nSubject: Hi"
    )
    assert e.sent_local == datetime(2026, 4, 8, 10, 22, 37)


def test_wrote_line_gives_sender_and_time() -> None:
    ko = split_text("네.\n2026년 8월 3일 (월) 오전 10:00, 전견본 <sample.jeon@x.example>님이 작성:\n> 원문")
    assert ko[1].header is not None
    assert (ko[1].header.sender_name, ko[1].header.sender_address) == ("전견본", "sample.jeon@x.example")
    assert ko[1].header.sent_local == datetime(2026, 8, 3, 10, 0)
    en = split_text("OK.\nOn Fri, Aug 14, 2026 at 4:50 PM Lena Example <lena@x.example> wrote:\n> body")
    assert en[1].header is not None
    assert (en[1].header.sender_name, en[1].header.sender_address) == ("Lena Example", "lena@x.example")
    assert en[1].header.sent_local == datetime(2026, 8, 14, 16, 50)


def test_apple_forward_header_inside_angle_quote() -> None:
    text = (
        "참고하세요.\n"
        "> 전달된 메일:\n"
        "> **보낸 사람:** 함예시 <sample.ham@x.example>\n"
        "> **제목:** RE: 회의실 배치\n"
        "> **날짜:** August 7, 2026 at 4:50:00 PM GMT+9\n"
        "> **받는 사람:** 고견본 <sample.ko@x.example>\n"
        ">\n"
        "> 원문 내용"
    )
    segs = split_text(text)
    assert [s.kind for s in segs] == ["new", "quote"]
    header = segs[1].header
    assert header is not None and header.sender_address == "sample.ham@x.example"
    assert header.sent_local == datetime(2026, 8, 7, 16, 50)
    assert [p.address for p in header.to] == ["sample.ko@x.example"]
    assert segs[1].text.strip() == "원문 내용"


def test_stored_wrote_header_reparses_to_sender_and_time() -> None:
    # 저장된 머리글은 parse_header로 다시 읽는다(파싱 실패 탭·복원 메일).
    # Gmail HTML의 gmail_attr도 같은 줄이다.
    h = parse_header("2026년 8월 3일 (월) 오전 10:00, 전견본 <sample.jeon@x.example>님이 작성:")
    assert (h.sender_address, h.sent_local) == ("sample.jeon@x.example", datetime(2026, 8, 3, 10, 0))


def _html_segments(html: str) -> list:
    from mailmgr.features.ingestion.html import markdown_of, split_html

    return split_html(html, lambda n: markdown_of(n, lambda s: None))


def test_gmail_html_attr_line_is_the_header_of_its_blockquote() -> None:
    # gmail_attr 줄과 blockquote가 두 블록으로 갈라져 머리 없는 인용이 되던 문제(2026-11-26 파일럿 e2e)
    segs = _html_segments(
        '<div dir="ltr">네, 확인했습니다.</div><div class="gmail_quote">'
        '<div dir="ltr" class="gmail_attr">2026년 8월 3일 (월) 오전 10:00, 전견본 '
        "&lt;sample.jeon@x.example&gt;님이 작성:<br></div>"
        '<blockquote class="gmail_quote"><div dir="ltr">원문 내용입니다.</div></blockquote></div>'
    )
    assert [s.kind for s in segs] == ["new", "quote"]
    header = segs[1].header
    assert header is not None and header.sender_address == "sample.jeon@x.example"
    assert header.sent_local == datetime(2026, 8, 3, 10, 0)
    assert "원문 내용입니다." in segs[1].text and "작성:" not in segs[1].text


def test_apple_html_forward_header_inside_cite_blockquote() -> None:
    segs = _html_segments(
        '<div>참고하세요.</div><blockquote type="cite"><div>전달된 메일:</div>'
        "<div><b>보낸 사람:</b> 함예시 &lt;sample.ham@x.example&gt;</div>"
        "<div><b>제목:</b> RE: 회의실 배치</div>"
        "<div><b>날짜:</b> August 7, 2026 at 4:50:00 PM GMT+9</div>"
        "<div><b>받는 사람:</b> 고견본 &lt;sample.ko@x.example&gt;</div><br>"
        "<div>원문 내용입니다.</div></blockquote>"
    )
    assert [s.kind for s in segs] == ["new", "quote"]
    header = segs[1].header
    assert header is not None and header.sender_address == "sample.ham@x.example"
    assert header.sent_local == datetime(2026, 8, 7, 16, 50)
    assert "원문 내용입니다." in segs[1].text and "보낸 사람" not in segs[1].text


NESTED = (
    "새 본문\n\n"
    "**보낸 사람:** 김가상 <sample.kim@x.example>\n**보낸 날짜:** 2026년 8월 7일 금요일 오후 2:20\n"
    "**받는 사람:** 함예시 <sample.ham@x.example>\n**제목:** RE: 자료 양식\n\n김 본문\n\n"
    "2026년 8월 7일 (금) 오전 11:40, 연예시 <sample.yeon@x.example>님이 작성:\n\n"
    "> 연 본문\n>\n> ------- Original Message -------\n> 보낸사람 : 안견본 <ahn@x.example>\n"
    "> 받는사람 : 연예시 <sample.yeon@x.example>\n> 날짜 : 2026-08-07 09:10:00\n"
    "> 제목 : RE: 자료 양식\n>\n> 안 본문"
)


def test_nested_quotes_inside_a_quote_are_split() -> None:
    # 인용 안의 인용(한 줄 머리글 + '>' 블록, 그 안의 Original Message)을 다시 나눈다(2026-11-26 파일럿 e2e)
    segs = split_text(NESTED)
    assert [s.kind for s in segs] == ["new", "quote", "quote", "quote"]
    assert [s.header.sender_address for s in segs[1:] if s.header] == [
        "sample.kim@x.example",
        "sample.yeon@x.example",
        "ahn@x.example",
    ]
    assert [s.text.strip() for s in segs[1:]] == ["김 본문", "연 본문", "안 본문"]


def test_text_quotes_inside_an_html_quote_are_split() -> None:
    segs = _html_segments(
        '<p>새 본문</p><div id="divRplyFwdMsg">From: 마가상 &lt;ma@x.example&gt;<br>'
        "Sent: 2026-08-14 15:00<br>To: 곽예시 &lt;kwak@x.example&gt;<br>Subject: FW: 점검 결과</div>"
        "<p>마 본문</p><p>---------- Forwarded message ---------<br>From: 허견본 &lt;heo@x.example&gt;<br>"
        "Date: 2026년 8월 14일 (금) 오후 2:20<br>Subject: RE: 점검 결과<br>"
        "To: 마가상 &lt;ma@x.example&gt;</p>"
        "<p>허 본문</p>"
    )
    assert [s.kind for s in segs] == ["new", "quote", "quote"]
    assert [s.header.sender_address for s in segs[1:] if s.header] == ["ma@x.example", "heo@x.example"]
    assert segs[2].header is not None and segs[2].header.sent_local == datetime(2026, 8, 14, 14, 20)
    assert "허 본문" in segs[2].text and "허 본문" not in segs[1].text


def test_more_korean_client_dates_and_wrote_lines() -> None:
    assert parse_date("2026-08-13 오후 4:50") == datetime(2026, 8, 13, 16, 50)
    assert parse_date("26/8/13 오후 2:20 (GMT+09:00)") == datetime(2026, 8, 13, 14, 20)
    assert parse_date("2026. 8. 18. 오전 9:10") == datetime(2026, 8, 18, 9, 10)
    apple = parse_header("2026. 8. 18. 오전 9:10, 최가상 <minjae@x.example> 작성:")
    assert (apple.sender_address, apple.sent_local) == ("minjae@x.example", datetime(2026, 8, 18, 9, 10))
    naver = parse_header("2026년 8월 17일 월요일 오전 9:10, 길상훈님이 작성한 메시지:")
    assert (naver.sender_name, naver.sent_local) == ("길상훈", datetime(2026, 8, 17, 9, 10))


def test_forwarded_block_may_start_with_subject_after_separator() -> None:
    segs = split_text(
        "참고\n-------- 전달된 메시지 --------\n제목: RE: 시험 조건\n날짜: 2026-08-13 오후 4:50\n"
        "보낸 사람: 방예시 <bang@x.example>\n받는 사람: 유견본 <yoo@x.example>\n\n방 본문"
    )
    assert [s.kind for s in segs] == ["new", "quote"]
    assert segs[1].header is not None and segs[1].header.sender_address == "bang@x.example"
    assert segs[1].text.strip() == "방 본문"


def test_html_plain_blockquote_after_wrote_line_is_split_from_new_body() -> None:
    segs = _html_segments(
        "<p>새 본문</p><p>2026년 8월 14일 (금) 오후 4:50, 김도윤 &lt;kim@x.example&gt;님이 작성:</p>"
        '<blockquote><p>김 본문</p><blockquote type="cite"><p>황 본문</p></blockquote></blockquote>'
    )
    assert segs[0].kind == "new" and "김 본문" not in segs[0].text and "작성:" not in segs[0].text
    quotes = [s for s in segs if s.kind == "quote" and s.text.strip()]
    assert quotes[0].header is not None and quotes[0].header.sender_address == "kim@x.example"
    assert "김 본문" in quotes[0].text
    assert any(s.text.strip() == "황 본문" for s in quotes)


def test_headerless_quote_starting_with_wrote_line_uses_it() -> None:
    from mailmgr.features.ingestion.domain.quote_boundary import split_nested
    from mailmgr.features.ingestion.domain.quotes import QuoteHeader, Segment

    text = "2026. 8. 18. 오전 9:10, 최가상 <minjae@x.example> 작성:\n\n고견본 님, 공유합니다."
    segs = split_nested([Segment("new", "새 본문"), Segment("quote", text, QuoteHeader(raw=""))])
    assert segs[1].header is not None and segs[1].header.sender_address == "minjae@x.example"
    assert segs[1].text.strip() == "고견본 님, 공유합니다."


@pytest.mark.parametrize(
    "header",
    [
        # v1.2 명세 "인용 구분자 모양" 표의 모양들(2026-11-26 파일럿 e2e에서 나뉘지 않음)
        "发件人: 李伟 <wei@x.example>\n发送时间: 2026年8月10日 16:50\n"
        "收件人: 최가상 <choi@x.example>\n主题: RE: 일정",
        "差出人: 佐藤 <sato@x.example>\n送信日時: 2026年8月12日 9:10\n"
        "宛先: Anna <anna@x.example>\n件名: RE: schedule",
        "보낸이(From): 홍길동 <hong@x.example>\n보낸 날짜: 2026-08-03 09:12\n"
        "받는이(To): 김 <kim@x.example>\n주제: 일정",
        "발신: 홍길동 <hong@x.example>\n날 짜: 2026-08-03 09:12\n받는이: 김 <kim@x.example>\n메일 제목: 일정",
        "发件人：李伟 <wei@x.example>\n发送时间：2026年8月11日 8:10\n"
        "收件人：최가상 <choi@x.example>\n主题：RE: 일정",
    ],
)
def test_cjk_and_groupware_header_blocks(header: str) -> None:
    segs = split_text("새 본문\n\n" + header + "\n\n원래 본문")
    assert [s.kind for s in segs] == ["new", "quote"]
    h = segs[1].header
    assert h is not None and h.sender_address and h.sent_local is not None and h.to
    assert segs[1].text.strip() == "원래 본문"


@pytest.mark.parametrize(
    "line,sender,sent",
    [
        (
            "在 2026年8月3日 09:12，张伟 <zhang@x.example> 写道：",
            "zhang@x.example",
            datetime(2026, 8, 3, 9, 12),
        ),
        (
            "2026年8月3日(月) 9:12 山田太郎 <yamada@x.example>:",
            "yamada@x.example",
            datetime(2026, 8, 3, 9, 12),
        ),
        (
            "On 8/3/2026 9:12 AM, 홍길동 <hong@x.example> wrote:",
            "hong@x.example",
            datetime(2026, 8, 3, 9, 12),
        ),
        (
            "On Aug 3, 2026, at 9:12 AM, 홍길동 <hong@x.example> wrote:",
            "hong@x.example",
            datetime(2026, 8, 3, 9, 12),
        ),
        (
            "2026년 8월 3일 월요일 오전 9:12, 홍길동 <hong@x.example> 님이 작성하였습니다:",
            "hong@x.example",
            datetime(2026, 8, 3, 9, 12),
        ),
        (
            "2026년 8월 3일 월요일 오전 9:12, 홍길동 <hong@x.example>님의 말:",
            "hong@x.example",
            datetime(2026, 8, 3, 9, 12),
        ),
    ],
)
def test_one_line_headers_of_other_clients(line: str, sender: str, sent: datetime) -> None:
    segs = split_text("네.\n" + line + "\n> 원문")
    assert segs[1].header is not None
    assert (segs[1].header.sender_address, segs[1].header.sent_local) == (sender, sent)


def test_lotus_notes_forwarded_by_line_starts_a_quote() -> None:
    segs = split_text("새 본문\n\n----- Forwarded by 김도윤/Volt on 2026-08-13 14:20 -----\n\n김 본문")
    assert [s.kind for s in segs] == ["new", "quote"]
    h = segs[1].header
    # Notes 계층 이름의 조직(/Volt)은 떼고 이름만 둔다(일반화 7a단계, 2026-12-06)
    assert h is not None and h.sender_name == "김도윤" and h.sent_local == datetime(2026, 8, 13, 14, 20)
    assert segs[1].text.strip() == "김 본문"


def test_wrote_line_without_angle_lines_starts_a_quote() -> None:
    # HTML이 글자로 풀려 '>' 없이 이어지는 인용(2026-11-26 파일럿 e2e)
    segs = split_text(
        "Understood.\n\nOn Wed, Aug 12, 2026 at 9:10 AM 佐藤 由美 <yumi@x.example> wrote:\n\n"
        "Keller さん、お疲れ様です。"
    )
    assert [s.kind for s in segs] == ["new", "quote"]
    h = segs[1].header
    assert (
        h is not None
        and h.sender_address == "yumi@x.example"
        and h.sent_local == datetime(2026, 8, 12, 9, 10)
    )
    assert segs[1].text.strip() == "Keller さん、お疲れ様です。"
    # 날짜를 읽지 못하는 "wrote:" 줄은 본문으로 둔다
    assert [s.kind for s in split_text("He said on Monday he wrote:\n\n본문")] == ["new"]


def test_header_with_deeper_quoted_body_keeps_the_body() -> None:
    # 머리글 줄보다 한 겹 깊은 '>' 본문이 머리 없는 조각으로 떨어져 복원 메일 본문이 비던 문제(2026-11-26)
    segs = split_text(
        "새 본문\n\n> On Fri, Aug 14, 2026 at 4:50 PM Lena <lena@x.example> wrote:\n>\n"
        "> > Anna, Q3 is 40%.\n> >"
    )
    quotes = [s for s in segs if s.kind == "quote"]
    assert len(quotes) == 1
    assert quotes[0].header is not None and quotes[0].header.sender_address == "lena@x.example"
    assert quotes[0].text.strip() == "Anna, Q3 is 40%."


def test_bare_gt_line_inside_header_quote_stays_quoted_body() -> None:
    # Outlook식 머리 블록 인용 안의 머리 없는 `>` 줄(메뉴 경로)은 인용된 사람이 쓴 글이다(2026-12-09).
    # 전에는 그 줄이 머리 없는 인용으로 잘리고 뒤 글이 새 본문 조각으로 나왔다.
    text = (
        "확인했습니다.\n\n"
        "보낸 사람: 가상인 <sender@example.test>\n"
        "보낸 날짜: 2026년 11월 9일 월요일 오후 3:38\n"
        "받는 사람: 독자 <reader@example.test>\n"
        "제목: 점검 안내\n\n"
        "점검표를 내 주세요.\n"
        "> 포털 > 보안 > 점검표\n"
        "예외 목록은 따로 냅니다."
    )
    segs = split_text(text)
    assert [s.kind for s in segs] == ["new", "quote"]
    assert segs[1].text.endswith("예외 목록은 따로 냅니다.")
    assert "> 포털 > 보안 > 점검표" in segs[1].text


def test_deeper_gt_level_inside_gt_quote_is_still_split() -> None:
    # `>` 겹으로 표시된 인용 안의 더 깊은 겹은 지금처럼 인용으로 나눈다
    text = "답장\n\nOn Mon, Nov 9, 2026 at 3:38 PM 가상인 <sender@example.test> wrote:\n> 첫 겹\n> > 둘째 겹"
    segs = split_text(text)
    assert [s.kind for s in segs] == ["new", "quote", "quote"]
