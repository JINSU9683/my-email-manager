"""앵커 기반 서명 제거(strip_signature)와 서명 줄 판정 시험."""

from __future__ import annotations

import pytest

from mailmgr.features.ingestion.domain.signatures import (
    looks_like_signature_line,
    signature_of,
    strip_signature,
)

CUSTOM_ANCHORS = ("www.example.test", "Example Electronics", "Sample-ro", "가상시 샘플로")

STANDARD = """안녕하세요, 홍길동 연구원입니다.

요청하신 자료 전달드립니다.

감사합니다.

홍길동 GILDONG HONG
연구원 / 예시제품개발팀
T +82-31-000-0011
M +82-10-0000-0012
E gildong.hong@example.test
www.example.test/worldwide"""

MENTION = """안녕하세요.

@이견본 연구원 예시제품개발팀 <mailto:sample.lee@example.test>

해당 내용 확인 부탁드립니다.

감사합니다.

김예시 Yeesi Kim
책임연구원 / 예시제품개발팀
T +82-31-000-0013
www.example.test"""

ONLY_CONTACTS = """T +82-31-000-0014 M +82-10-0000-0015
www.example.test"""

NO_SIGNATURE = """안녕하세요.

요청하신 내용을 확인했습니다.

추가 검토 후 회신드리겠습니다.

감사합니다."""

SEPARATOR = """안녕하세요.

자료 전달드립니다.

감사합니다.

--------------------
홍길동 GILDONG HONG
연구원 / 예시제품개발팀
T +82-31-000-0011"""

MANY_BLANKS = """안녕하세요.

요청하신 자료 전달드립니다.





홍길동 GILDONG HONG
연구원 / 예시제품개발팀
T +82-31-000-0011"""

PHONE_IN_BODY = """안녕하세요.

연락처는 T +82-31-000-0011입니다.
회의 일정 확인 부탁드립니다.

감사합니다."""


STANDARD_KEPT = "안녕하세요, 홍길동 연구원입니다.\n\n요청하신 자료 전달드립니다.\n\n감사합니다."


@pytest.mark.parametrize(
    ("segment", "expected"),
    [
        pytest.param(STANDARD, STANDARD_KEPT, id="1-standard"),
        pytest.param(MENTION, MENTION.split("\n\n김예시")[0], id="2-mailto-mention"),
        pytest.param(ONLY_CONTACTS, ONLY_CONTACTS, id="3-whole-body-guard"),
        pytest.param(NO_SIGNATURE, NO_SIGNATURE, id="4-no-signature"),
        pytest.param(SEPARATOR, "안녕하세요.\n\n자료 전달드립니다.\n\n감사합니다.", id="5-separator"),
        pytest.param(MANY_BLANKS, "안녕하세요.\n\n요청하신 자료 전달드립니다.", id="6-many-blanks"),
        pytest.param(PHONE_IN_BODY, PHONE_IN_BODY, id="7-phone-in-body"),
    ],
)
def test_strip_signature_spec_cases(segment: str, expected: str) -> None:
    assert strip_signature(segment, CUSTOM_ANCHORS) == expected
    # 반복 실행해도 결과가 같다.
    assert strip_signature(strip_signature(segment, CUSTOM_ANCHORS), CUSTOM_ANCHORS) == expected


def test_crlf_line_endings() -> None:
    got = strip_signature(STANDARD.replace("\n", "\r\n"))
    assert got == STANDARD_KEPT.replace("\n", "\r\n")


def test_anchor_in_middle_of_line_removes_whole_line() -> None:
    body = "자료 보내드립니다.\n\n홍길동 Gildong Hong\n예시제품개발팀 | Example Electronics"
    assert strip_signature(body, CUSTOM_ANCHORS) == "자료 보내드립니다."


def test_anchor_mention_in_sentence_is_not_a_signature() -> None:
    # 앵커 줄 자체가 본문 문장이면 앵커로 쓰지 않고 다음 앵커를 본다.
    content = "자세한 내용은 www.example.test 에서 확인 가능합니다.\n\n감사합니다."
    body = content + "\n\n홍길동\nT +82-31-000-0000"
    assert strip_signature(body, CUSTOM_ANCHORS) == content


def test_body_sentence_after_anchor_blocks_that_anchor() -> None:
    # 앵커 아래에 본문 문장이 이어지면 그 앵커는 끝 서명이 아니다(본문 손실 방지).
    body = "안녕하세요.\n\n참고 사이트\nwww.example.test\n회의 일정 확인 부탁드립니다.\n\n감사합니다."
    assert strip_signature(body, CUSTOM_ANCHORS) == body


def test_long_disclaimer_after_anchor_is_removed_with_signature() -> None:
    disclaimer = "This e-mail and any attachments are confidential and intended solely for the addressee."
    body = f"자료 전달드립니다.\n\n홍길동\nT +82-31-000-0000\n\n{disclaimer}"
    assert strip_signature(body) == "자료 전달드립니다."


def test_markdown_emphasis_on_phone_prefix() -> None:
    body = "자료 전달드립니다.\n\n**홍길동** Gildong Hong\n**T** +82-31-000-0000"
    assert strip_signature(body) == "자료 전달드립니다."


@pytest.mark.parametrize(
    "text",
    [
        "T +82-31-000-0011",
        "M +82-10-0000-0012",
        "F +82-31-000-0016",
        "T +82-31-000-0014 M +82-10-0000-0015",
        "www.example.test/worldwide",
        "Example Electronics",
        "100, Sample-ro, Example-dong",
        "가상시 샘플로 100",
    ],
)
def test_anchor_regex_matches(text: str) -> None:
    assert strip_signature("본문입니다.\n\n" + text, CUSTOM_ANCHORS) == "본문입니다."


@pytest.mark.parametrize(
    "text",
    [
        "@이견본 연구원 예시제품개발팀 <mailto:sample.lee@example.test>",
        "연락처는 T +82-31-000-0011입니다.",
        "Tel 031-000-0011",
        "example.test",
    ],
)
def test_anchor_regex_ignores(text: str) -> None:
    body = "본문입니다.\n\n" + text
    assert strip_signature(body, CUSTOM_ANCHORS) == body


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("", True),
        ("   ", True),
        ("----------------", True),
        ("================", True),
        ("________________", True),
        ("────────────────", True),
        ("홍길동 GILDONG HONG", True),
        ("연구원 / 예시제품개발팀", True),
        ("책임연구원", True),
        ("Example Electronics", True),
        ("E gildong.hong@example.test", True),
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
    assert sig.startswith("홍길동 GILDONG HONG") and sig.endswith("www.example.test/worldwide")
    assert STANDARD.endswith(sig)


def test_signature_of_falls_back_to_closing_rules_without_anchor() -> None:
    # "-- " 구분자 경우는 test_normalization_rules.py::test_signature_is_a_trailing_block이 본다.
    assert signature_of(PHONE_IN_BODY) == ""  # 맺음말은 본문에 남는다(4c, 2026-12-05)


def test_custom_anchor_literal_case_and_horizontal_space() -> None:
    body = "자료입니다.\n\nExample\t  ELECTRONICS (Lab.)"
    anchors = ("  Example Electronics (Lab.)  ", " ")
    assert strip_signature(body) == body
    assert strip_signature(body, anchors) == "자료입니다."
    assert signature_of(body, anchors) == "Example\t  ELECTRONICS (Lab.)"
    for tail in ("Example Electronics LabX", "Example\nElectronics (Lab.)"):
        assert strip_signature("자료입니다.\n\n" + tail, anchors).endswith(tail)


def test_custom_anchor_does_not_match_an_email_address() -> None:
    body = "자료입니다.\n\n@홍길동 <mailto:contact@sub.example.test>"
    assert strip_signature(body, ("example.test",)) == body
