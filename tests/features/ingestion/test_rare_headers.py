"""드문 머리 모양(일반화 7단계, 2026-12-06): v1.3.2 측정 모양을 본뜬 합성 예시. 이름·주소·회사는 가상이다."""

from __future__ import annotations

import time
from datetime import datetime

import pytest

from mailmgr.features.ingestion.domain.people import Person, notes_name
from mailmgr.features.ingestion.domain.quote_boundary import split_nested, split_text
from mailmgr.features.ingestion.domain.quotes import (
    QuoteHeader,
    Segment,
    parse_header,
    parse_wrote,
)
from mailmgr.features.ingestion.domain.signature_boundary import return_writer_signatures, split_signed_tails
from mailmgr.features.ingestion.html import markdown_of, split_html


def _split_html(html: str):
    return split_html(html, lambda node: markdown_of(node, lambda src: None))


# ── 7a. Lotus Notes 이름 ────────────────────────────────────────────────────
@pytest.mark.parametrize(
    ("value", "name"),
    [
        ("가상인/Example", "가상인"),
        ("가상인/Seoul/Example", "가상인"),
        ("CN=가상인/OU=시험팀/O=Example", "가상인"),
        ("가상인/Example@EXAMPLE", "가상인"),
        ("Jane Doe/Example", "Jane Doe"),
        ("가상인", "가상인"),
    ],
)
def test_notes_name(value: str, name: str) -> None:
    assert notes_name(value) == name


def test_lotus_forward_line_keeps_only_the_person_name() -> None:
    text = (
        "아래 메일 참고 바랍니다.\n\n"
        "----- Forwarded by 가상인/Example on 2026-08-13 14:20 -----\n\n"
        "시험 성적서 발행 일정을 공유드립니다."
    )
    quote = split_text(text)[-1]
    assert quote.kind == "quote"
    assert quote.header.sender_name == "가상인"
    assert quote.header.sent_local == datetime(2026, 8, 13, 14, 20)
    assert "Forwarded by 가상인/Example" in quote.header.raw


# ── 7b. `>` 인용 맨 앞의 한 줄 머리글 ──────────────────────────────────────
SIG = (
    "<table><tr><td>가상인 책임연구원</td></tr><tr><td>예시모빌리티㈜ | 시험팀</td></tr>"
    "<tr><td>T. 031-000-0000 | sender@example.test</td></tr></table>"
)


def test_apple_reply_line_inside_nested_cite_blockquote() -> None:
    # Apple Mail 전달 인용 안에 겹친 회신 인용: 한 줄 머리글이 안쪽 blockquote의 첫 문단이다
    html = (
        "<p>아래 메일들 참고하세요.</p>"
        '<div><br><blockquote type="cite"><p>전달된 메일:<br><b>보낸 사람:</b> 전달자 '
        "&lt;fwd@example.test&gt;<br><b>제목:</b> RE: 공용화<br><b>날짜:</b> August 18, 2026 at "
        "11:40:00 AM GMT+9<br><b>받는 사람:</b> 독자 &lt;reader@example.test&gt;</p>"
        '<br class="Apple-interchange-newline"><p>김 책임님, 공용화 건 참고하세요.</p>'
        "<p>전달자 드림</p><p>예시모빌리티㈜ 차량시험팀</p>"
        '<div><br><blockquote type="cite"><p>2026. 8. 18. 오전 9:10, 가상인 &lt;sender@example.test&gt; '
        '작성:</p><br class="Apple-interchange-newline"><p>전달자 님, 공용화 협의 건을 공유합니다.</p>'
        f"{SIG}</blockquote></div></blockquote></div>"
    )
    segs = _split_html(html)
    quotes = [s for s in segs if s.kind == "quote"]
    assert [q.header.sender_address for q in quotes] == ["fwd@example.test", "sender@example.test"]
    assert "작성:" not in quotes[0].text and "공용화 협의" not in quotes[0].text
    assert quotes[1].header.sent_local == datetime(2026, 8, 18, 9, 10)
    assert quotes[1].text.startswith("전달자 님, 공용화 협의 건을 공유합니다.")


def test_wrote_line_at_start_of_gt_block_in_text_quote() -> None:
    text = (
        "전달 본문\n\n"
        "> 2026년 8월 14일 (금) 오전 9:10, 가상인 <sender@example.test>님이 작성:\n>\n> 앞 메일 본문입니다."
    )
    segs = split_nested(split_text(text, bare_gt_quotes=False), bare_gt_quotes=False)
    assert segs[-1].kind == "quote"
    assert segs[-1].header.sender_address == "sender@example.test"
    assert segs[-1].text == "앞 메일 본문입니다."


def test_gt_block_without_header_stays_body_text_in_html() -> None:
    # 머리 없는 `>` 묶음은 HTML에서 본문 글로 둔다(2026-12-02 규칙 유지)
    text = "결재 문서 안내\n\n> 문서 이름: 시험 계획서\n> 상신자: 가상인"
    segs = split_text(text, bare_gt_quotes=False)
    assert [s.kind for s in segs] == ["new"]


# ── 7c. 서명 경계의 머리 없는 인용 ─────────────────────────────────────────
IMG = "![이미지](img:" + "a" * 64 + ")"
AUTHOR_SIG = (
    f"| {IMG} | 가상인 매니저 |\n|---|---|\n"
    f"| {IMG} | 예시모빌리티㈜ \\| 품질보증팀 |\n| {IMG} | sender@example.test |"
)
OTHER_SIG = "**다른이 과장**\n\n예시로드㈜ | 정비파트\n\nother@example.test\n\nwww.example.test"
AUTHOR = Person("가상인", "sender@example.test")


def _quote(text: str) -> Segment:
    return Segment(
        "quote", text, parse_wrote(f"2026년 8월 14일 (금) 오전 9:10, 가상인 <{AUTHOR.address}>님이 작성:")
    )


def test_other_persons_signed_text_after_authors_signature_is_a_headerless_quote() -> None:
    head = f"전 팀장님, 점검 결과를 확인했고 내부에 공유 중입니다.\n\n{AUTHOR_SIG}"
    tail = f"가상인 님, 현장 점검 결과입니다. 펌웨어 v3.2 상태에서 점검했습니다.\n\n{OTHER_SIG}"
    segs = split_signed_tails([_quote(f"{head}\n\n{tail}")], None)
    assert [s.kind for s in segs] == ["quote", "quote"]
    assert segs[0].text == head and segs[0].header.sender_address == AUTHOR.address
    assert segs[1].text == tail and segs[1].header is None
    # 원본에도 머리가 없는 인용이라 파싱 실패가 아니라 원본에 없음으로 센다(2026-12-06 사용자 결정)
    assert segs[1].header_absent and not segs[0].header_absent


def test_new_body_uses_the_mail_sender_as_author() -> None:
    head = f"고 책임님, 출하 확인 건 공유드립니다.\n\n{AUTHOR_SIG}"
    tail = "확인했습니다.\n\n다른이 드림\n\n예시모빌리티㈜ 시험팀"
    segs = split_signed_tails([Segment("new", f"{head}\n\n{tail}")], AUTHOR)
    assert [(s.kind, s.text) for s in segs] == [("new", head), ("quote", tail)]
    assert segs[1].header is None


@pytest.mark.parametrize(
    "text",
    [
        # 같은 사람의 서명이 두 번(전달 안내 뒤 자기 서명 표)
        "자료 확인했습니다.\n\n가상인 드림\n\n예시모빌리티㈜ 품질보증팀\n\n"
        f"고 책임님, 참고용으로 공유드립니다.\n\n{AUTHOR_SIG}",
        # 쓴 사람 서명 없이 본문 중간의 담당자 안내 블록
        f"담당자를 안내드립니다.\n\n{OTHER_SIG}\n\n위 담당자에게 문의해 주세요. 감사합니다.\n\n{AUTHOR_SIG}",
        # 쓴 사람 서명 뒤 글이 있지만 서명으로 끝나지 않음
        f"점검 결과 공유드립니다.\n\n{AUTHOR_SIG}\n\n추신: 사진은 따로 보내겠습니다.",
    ],
    ids=["same-person-twice", "contact-block-mid-body", "postscript-without-signature"],
)
def test_no_split_without_all_three_conditions(text: str) -> None:
    assert split_signed_tails([_quote(text)], None) == [_quote(text)]


def test_headerless_quote_without_author_is_not_split() -> None:
    seg = Segment("quote", f"본문입니다.\n\n{AUTHOR_SIG}\n\n다른 글입니다.\n\n{OTHER_SIG}")
    assert split_signed_tails([seg], None) == [seg]


def test_long_quote_mentioning_the_author_everywhere_does_not_stall() -> None:
    # 자르는 자리마다 앞 전체를 다시 훑으면 제곱 시간이 된다. 쓴 사람 이름이 문단마다 나오는 긴 인용.
    paragraph = f"가상인 님 의견입니다. 검토 결과를 공유드립니다.\n\n{AUTHOR_SIG}\n\n"
    seg = _quote(paragraph * 400)
    started = time.perf_counter()
    split_signed_tails([seg], None)
    assert time.perf_counter() - started < 2.0


def test_cut_goes_after_the_whole_authors_signature() -> None:
    # 서명 블록이 여러 문단(이름 직함, 조직, 주소, 면책 문구)이면 블록 끝에서 자른다
    sig = (
        "**가상인 과장**\n\n예시드라이브㈜ | 영업팀\n\nsender@example.test\n\n"
        f"경남 가상시 예시로 210 예시드라이브㈜\n\n{IMG}\n\n"
        "이 메일은 지정된 수신인만을 위한 것으로 법적으로 보호되는 정보를 포함할 수 있습니다."
    )
    head = f"노 과장님, 도면 회신 건의 진행 상황을 공유드립니다.\n\n{sig}"
    tail = f"확인했습니다. 내부 검토 후 다시 연락드리겠습니다.\n\n{OTHER_SIG}"
    segs = split_signed_tails([_quote(f"{head}\n\n{tail}")], None)
    assert [s.text for s in segs] == [head, tail]


# ── 8c. 머리 블록 앞의 전달 안내 줄 ────────────────────────────────────────
FWD_HEADER = (
    "**보낸 사람:** 둘째 <second@example.test>\n**제목:** RE: 출하 확인\n"
    "**날짜:** August 21, 2026 at 9:10:00 AM GMT+9\n**받는 사람:** 독자 <reader@example.test>"
)


@pytest.mark.parametrize("intro", ["전달된 메일:", "Begin forwarded message:"])
def test_forward_intro_line_belongs_to_the_header(intro: str) -> None:
    # 평 blockquote 안에 겹친 Apple 전달 인용을 글자로 다시 나눌 때(v1.3.2 V12-P11-M01)
    seg = Segment("quote", f"{intro}\n{FWD_HEADER}\n\n둘째 본문입니다.", QuoteHeader(raw=""))
    segs = split_nested([seg], bare_gt_quotes=False)
    assert [(s.header.sender_address if s.header else None, s.text) for s in segs] == [
        ("second@example.test", "둘째 본문입니다.")
    ]


def test_forward_intro_line_after_body_is_dropped_from_the_body() -> None:
    text = f"고연수 드림\n\n전달된 메일:\n\n{FWD_HEADER}\n\n둘째 본문입니다."
    segs = split_text(text, bare_gt_quotes=False)
    assert [s.text for s in segs] == ["고연수 드림", "둘째 본문입니다."]


# ── 인용 머리를 따르고 쓴 사람 서명만 돌려보냄(2026-12-10 사용자 결정) ─────────────
# 쓴 사람이 다른 사람 메일의 머리와 글을 자기 본문에 넣고 그 아래에 자기 서명을 단 경우에도 머리를 인용 경계로
# 따른다. 머리 아래 글 끝의 바깥 쓴 사람 서명만 바깥 조각으로 옮긴다.
PASTED_HEADER = "제목: 점검 일정 이관\n발신: 다른이 (8/24/2026, 1:52:24 PM GMT+9)\n수신: 가상수\n참조: 가상인"
AUTHOR_TEXT_SIG = "**가상인 대리**\n\n예시계전㈜ | 교정사업부\n\nsender@example.test\n\nwww.example.test"
OTHER_TEXT_SIG = "**다른이 과장**\n\n예시계전㈜ | 교정사업부\n\nother@example.test\n\nwww.example.test"
OUTER = "가상수 님, 계약은 9/1부터 제가 맡습니다. 다른이 과장님이 먼저 보낸 확인 내용은 아래에 남깁니다."
INNER = "장비별 시간은 계약 기록에도 확정으로 표시했습니다."


def _inner(text: str) -> Segment:
    return Segment("quote", text, parse_header(PASTED_HEADER))


@pytest.mark.parametrize("outer_kind", ["quote", "new"])
def test_header_stays_a_quote_and_the_outer_authors_signature_moves_back(outer_kind: str) -> None:
    outer = _quote(OUTER) if outer_kind == "quote" else Segment("new", OUTER)
    inner = _inner(f"{INNER}\n\n{AUTHOR_TEXT_SIG}")
    tail = _quote("더 깊은 인용입니다.")
    segs = return_writer_signatures([outer, inner, tail], AUTHOR)
    assert len(segs) == 3 and segs[2] == tail
    assert segs[0].kind == outer.kind and segs[0].header == outer.header
    assert segs[0].text == f"{OUTER}\n\n{AUTHOR_TEXT_SIG}"
    assert segs[1].header == inner.header and segs[1].text == INNER


@pytest.mark.parametrize(
    ("outer_text", "inner_text"),
    [
        # 정상 2단 인용: 안쪽 글이 머리 보낸 사람의 서명으로 끝난다
        (OUTER, f"{INNER}\n\n{OTHER_TEXT_SIG}"),
        # 정상 2단 인용: 안쪽 글에 서명이 없다
        (OUTER, INNER),
        # 바깥 조각이 이미 자기 서명으로 끝났다(그 아래 머리는 진짜 인용)
        (f"{OUTER}\n\n{AUTHOR_TEXT_SIG}", f"{INNER}\n\n{AUTHOR_TEXT_SIG}"),
    ],
    ids=["inner-senders-signature", "inner-without-signature", "outer-already-signed"],
)
def test_real_nested_quotes_keep_their_signatures(outer_text: str, inner_text: str) -> None:
    segs = [_quote(outer_text), _inner(inner_text)]
    assert return_writer_signatures(segs, None) == segs


def test_header_sent_by_the_outer_author_is_kept() -> None:
    # 자기 메일을 인용한 경우: 안쪽 머리 보낸 사람도 바깥 쓴 사람이면 서명 소유로 가를 수 없다
    inner = Segment(
        "quote", f"{INNER}\n\n{AUTHOR_TEXT_SIG}", parse_header(PASTED_HEADER.replace("다른이", "가상인"))
    )
    segs = [_quote(OUTER), inner]
    assert return_writer_signatures(segs, None) == segs


GERMAN_PASTED = QuoteHeader(
    raw="**Von:** 가상수 <mate@example.test>\n **Gesendet:** Montag, 10. August 2026 09:20\n"
    " **An:** Alex Sample <alex@partner.test>\n **Betreff:** RE: 사전 심사",
    sender_name="가상수",
    sender_address="mate@example.test",
)
PARTNER = "Alex Sample"
PARTNER_SIG = (
    f"**{PARTNER} Project Coordinator**\n\nSample GmbH | Project Management\n\nalex@partner.test\n\n"
    "This e-mail is confidential. If you are not the intended recipient, please notify the sender."
)


def _partner_quote(text: str) -> Segment:
    return Segment(
        "quote", text, QuoteHeader(raw="From: Alex", sender_name=PARTNER, sender_address="alex@partner.test")
    )


def test_outlook_header_keeps_its_quote_and_the_english_signature_moves_back() -> None:
    outer = _partner_quote("Hi,\n\nWe confirm the baseline for the follow-up.\n\nThank you.")
    inner = Segment("quote", f"Please use the review folder.\n\n{PARTNER_SIG}", GERMAN_PASTED)
    segs = return_writer_signatures([outer, inner], None)
    assert [s.header for s in segs] == [outer.header, GERMAN_PASTED]
    assert segs[0].text.endswith(f"Thank you.\n\n{PARTNER_SIG}")
    assert segs[1].text == "Please use the review folder."


def test_image_only_signature_gives_no_owner_evidence() -> None:
    # 그림만 있는 서명에는 이름·주소가 없어 누구 서명인지 글로 가를 수 없다: 진짜 인용으로 둔다
    outer = _partner_quote("Hi,\n\nThanks for the update.\n\nThank you.")
    inner = Segment(
        "quote", "Please use the review folder.\n\n![이미지](img:" + "c" * 64 + ")", GERMAN_PASTED
    )
    assert return_writer_signatures([outer, inner], None) == [outer, inner]
