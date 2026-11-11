"""앵커 기반 서명 제거(strip_signature)와 서명 줄 판정 시험."""

from __future__ import annotations

import pytest

from mailmgr.features.ingestion.domain.signatures import (
    SIGNATURE_ANCHOR_RE,
    looks_like_signature_line,
    signature_of,
    strip_signature,
)

STANDARD = """안녕하세요, 강우영 연구원입니다.

요청하신 자료 전달드립니다.

감사합니다.

강우영 WOOYOUNG KANG
연구원 / 전동화시스템설계팀
T +82-31-368-7721
M +82-10-2994-0428
E wooyoung.kang@hyundai.com
www.hyundai.com/worldwide"""

MENTION = """안녕하세요.

@정지균 연구원 전동화시스템설계팀 <mailto:jigyun@hyundai.com>

해당 내용 확인 부탁드립니다.

감사합니다.

손병관 Byungkwan Son
책임연구원 / 전동화시스템설계팀
T +82-31-368-6587
www.hyundai.com"""

ONLY_CONTACTS = """T +82-31-368-1133 M +82-10-6579-7896
www.hyundai.com"""

NO_SIGNATURE = """안녕하세요.

요청하신 내용을 확인했습니다.

추가 검토 후 회신드리겠습니다.

감사합니다."""

SEPARATOR = """안녕하세요.

자료 전달드립니다.

감사합니다.

--------------------
강우영 WOOYOUNG KANG
연구원 / 전동화시스템설계팀
T +82-31-368-7721"""

MANY_BLANKS = """안녕하세요.

요청하신 자료 전달드립니다.





강우영 WOOYOUNG KANG
연구원 / 전동화시스템설계팀
T +82-31-368-7721"""

PHONE_IN_BODY = """안녕하세요.

연락처는 T +82-31-368-7721입니다.
회의 일정 확인 부탁드립니다.

감사합니다."""


STANDARD_KEPT = "안녕하세요, 강우영 연구원입니다.\n\n요청하신 자료 전달드립니다.\n\n감사합니다."


@pytest.mark.parametrize(
    ("segment", "expected"),
    [
        pytest.param(STANDARD, STANDARD_KEPT, id="1-standard"),
        pytest.param(MENTION, MENTION.split("\n\n손병관")[0], id="2-mailto-mention"),
        pytest.param(ONLY_CONTACTS, ONLY_CONTACTS, id="3-whole-body-guard"),
        pytest.param(NO_SIGNATURE, NO_SIGNATURE, id="4-no-signature"),
        pytest.param(SEPARATOR, "안녕하세요.\n\n자료 전달드립니다.\n\n감사합니다.", id="5-separator"),
        pytest.param(MANY_BLANKS, "안녕하세요.\n\n요청하신 자료 전달드립니다.", id="6-many-blanks"),
        pytest.param(PHONE_IN_BODY, PHONE_IN_BODY, id="7-phone-in-body"),
    ],
)
def test_strip_signature_spec_cases(segment: str, expected: str) -> None:
    assert strip_signature(segment) == expected
    # 반복 실행해도 결과가 같다.
    assert strip_signature(strip_signature(segment)) == expected


def test_crlf_line_endings() -> None:
    got = strip_signature(STANDARD.replace("\n", "\r\n"))
    assert got == STANDARD_KEPT.replace("\n", "\r\n")


def test_anchor_in_middle_of_line_removes_whole_line() -> None:
    body = "자료 보내드립니다.\n\n홍길동 Gildong Hong\n전동화시스템설계팀 | Hyundai Motor Company"
    assert strip_signature(body) == "자료 보내드립니다."


def test_anchor_mention_in_sentence_is_not_a_signature() -> None:
    # 앵커 줄 자체가 본문 문장이면 앵커로 쓰지 않고 다음 앵커를 본다.
    body = "자세한 내용은 www.hyundai.com 에서 확인 가능합니다.\n\n감사합니다.\n\n홍길동\nT +82-31-368-0000"
    assert strip_signature(body) == "자세한 내용은 www.hyundai.com 에서 확인 가능합니다.\n\n감사합니다."


def test_body_sentence_after_anchor_blocks_that_anchor() -> None:
    # 앵커 아래에 본문 문장이 이어지면 그 앵커는 끝 서명이 아니다(본문 손실 방지).
    body = "안녕하세요.\n\n참고 사이트\nwww.hyundai.com\n회의 일정 확인 부탁드립니다.\n\n감사합니다."
    assert strip_signature(body) == body


def test_long_disclaimer_after_anchor_is_removed_with_signature() -> None:
    disclaimer = "This e-mail and any attachments are confidential and intended solely for the addressee."
    body = f"자료 전달드립니다.\n\n홍길동\nT +82-31-368-0000\n\n{disclaimer}"
    assert strip_signature(body) == "자료 전달드립니다."


def test_markdown_emphasis_on_phone_prefix() -> None:
    body = "자료 전달드립니다.\n\n**홍길동** Gildong Hong\n**T** +82-31-368-0000"
    assert strip_signature(body) == "자료 전달드립니다."


@pytest.mark.parametrize(
    "text",
    [
        "T +82-31-368-7721",
        "M +82-10-2994-0428",
        "F +82-31-368-1234",
        "T +82-31-368-1133 M +82-10-6579-7896",
        "www.hyundai.com/worldwide",
        "Hyundai Motor Company",
        "150, Hyundaiyeonguso-ro, Namyang-eup",
        "경기도 화성시 남양읍 현대연구소로 150",
    ],
)
def test_anchor_regex_matches(text: str) -> None:
    assert SIGNATURE_ANCHOR_RE.search(text)


@pytest.mark.parametrize(
    "text",
    [
        "@정지균 연구원 전동화시스템설계팀 <mailto:jigyun@hyundai.com>",
        "연락처는 T +82-31-368-7721입니다.",
        "Tel 031-368-7721",
        "hyundai.com",
    ],
)
def test_anchor_regex_ignores(text: str) -> None:
    assert not SIGNATURE_ANCHOR_RE.search(text)


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("", True),
        ("   ", True),
        ("----------------", True),
        ("================", True),
        ("________________", True),
        ("────────────────", True),
        ("강우영 WOOYOUNG KANG", True),
        ("연구원 / 전동화시스템설계팀", True),
        ("책임연구원", True),
        ("Hyundai Motor Company", True),
        ("E wooyoung.kang@hyundai.com", True),
        ("감사합니다.", False),
        ("확인 부탁드립니다.", False),
        ("자료 전달드립니다.", False),
        ("검토 요청함", False),
        ("확인했음", False),
        ("가능할까요?", False),
        ("가" * 61, False),
    ],
)
def test_looks_like_signature_line(line: str, expected: bool) -> None:
    assert looks_like_signature_line(line) is expected


def test_signature_of_uses_anchor_block_and_keeps_closing_in_body() -> None:
    sig = signature_of(STANDARD)
    assert sig.startswith("강우영 WOOYOUNG KANG") and sig.endswith("www.hyundai.com/worldwide")
    assert STANDARD.endswith(sig)


def test_signature_of_falls_back_to_closing_rules_without_anchor() -> None:
    assert signature_of("본문\n\n-- \nAlice\nCompany\n010-1234-5678") == "-- \nAlice\nCompany\n010-1234-5678"
    assert signature_of(PHONE_IN_BODY) == "감사합니다."
