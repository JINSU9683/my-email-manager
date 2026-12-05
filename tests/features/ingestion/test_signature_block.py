"""서명 블록 규칙(4c, 2026-12-05): 끝에서 위로 서명 종류 줄을 모으고 가장 위 시작 줄부터를 서명으로 둔다.

맺음말("감사합니다.", "Best regards,")은 본문에 남긴다.
v1.3.1 측정 모양을 본뜬 합성 예시이며 이름·주소·회사는 가상이다.
"""

from __future__ import annotations

import pytest

from mailmgr.features.ingestion.domain.signatures import signature_of, strip_signature

IMG = "![이미지](img:" + "a" * 64 + ")"
TABLE = (
    f"| {IMG} | 가상인 책임연구원 PE팀장 |\n"
    "|---|---|\n"
    f"| {IMG} | 예시모빌리티㈜ \\| 구동개발실 PE팀 |\n"
    f"| {IMG} | T. 031-000-0000 \\| sender@example.test |\n"
    f"| {IMG} | 경기도 가상시 예시로 77 예시모빌리티 R&D센터 |"
)
BODY = "검토 범위를 공유드립니다.\n\n궁금한 점은 언제든 문의해 주세요. 감사합니다."


def test_table_signature_after_closing_sentence() -> None:
    assert signature_of(f"{BODY}\n\n{TABLE}") == TABLE


def test_table_signature_without_closing() -> None:
    body = f"진 책임님, 인버터 모듈 관련 메일을 전달드립니다.\n\n{TABLE}"
    assert signature_of(body) == TABLE


def test_table_signature_with_english_notice_after_it() -> None:
    table = (
        f"| {IMG} | Minho Ga |\n|---|---|\n"
        f"| {IMG} | Example Motortech Co., Ltd. \\| 개발팀 |\n"
        f"| {IMG} | minho.ga@example.test |"
    )
    notice = "This message and any attachments are confidential and intended solely for the addressee."
    sig = f"{table}\n\n{notice}"
    assert signature_of(f"{BODY}\n\n{sig}") == sig


def test_table_signature_followed_by_logo_images() -> None:
    sig = f"{TABLE}\n\n{IMG}\n\n{IMG}"
    assert signature_of(f"{BODY}\n\n{sig}") == sig


def test_bold_name_title_line_without_closing() -> None:
    sig = (
        f"**가상인 책임연구원**\n\n예시모빌리티㈜ | 시험팀\n\nM 010-0000-0000 | sender@example.test\n\n{IMG}"
    )
    body = "회신을 받은 뒤 시험 조건을 확정하겠습니다. 참조로 공유드립니다.\n\n" + sig
    assert signature_of(body) == sig


def test_korean_notice_sentence_ends_the_signature() -> None:
    sig = (
        "**가상인 과장**\n\n예시드라이브㈜ | 영업팀\n\nsender@example.test\n\n"
        f"경남 가상시 예시로 210 예시드라이브㈜\n\n{IMG}\n\n"
        "이 메일은 지정된 수신인만을 위한 것으로 법적으로 보호되는 정보를 포함할 수 있습니다."
    )
    body = "업무에 참고해 주시기 바랍니다. 감사합니다.\n\n" + sig
    assert signature_of(body) == sig


def test_closing_sentence_stays_in_body() -> None:
    sig = f"**가상인 매니저**\n\n예시모빌리티㈜ | 총무팀\n\nsender@example.test\n\n{IMG}"
    body = "연휴 운영을 안내드립니다.\n\n자세한 사항은 총무팀으로 문의 바랍니다. 감사합니다.\n\n" + sig
    assert signature_of(body) == sig


def test_signoff_line_starts_the_signature() -> None:
    body = "일정은 다시 안내드리겠습니다.\n\n감사합니다.\n\n가상인 드림\n\n예시기술연구원 시험인증센터"
    assert signature_of(body) == "가상인 드림\n\n예시기술연구원 시험인증센터"


def test_restored_body_with_single_line_breaks() -> None:
    sig = "가상인 책임연구원\n예시모빌리티㈜ | 구동설계팀\nsender@example.test\n경기도 가상시 예시로 77"
    assert signature_of("공급 일정 회신입니다. 일정 반영에 참고해 주세요.\n" + sig) == sig


def test_english_name_title_line() -> None:
    sig = f"**Lukas Example Senior FAE**\n\nExample Semiconductors GmbH | Field Application\n\n{IMG}"
    sig = sig.replace("\n\n" + IMG, "\n\n+49-000-5550-217 | lukas@example.test\n\n" + IMG)
    assert signature_of("Q3 allocation is what sales has agreed.\n\n" + sig) == sig


def test_closing_and_logo_only_is_not_a_text_signature() -> None:
    assert signature_of(f"접수를 확인했습니다.\n\n감사합니다.\n\n{IMG}") in ("", IMG)


@pytest.mark.parametrize(
    "body",
    [
        "회의 결과 공유드립니다.\n\n담당: 가상인 책임연구원",  # 본문 끝의 사람 언급(연락처 없음)
        "아래 표를 참고해 주세요.\n\n| 항목 | 값 |\n|---|---|\n| 압력 | 2.4 bar |\n| 온도 | 85 ℃ |",
        "확인 부탁드립니다.\n\n감사합니다.",
        "- 첫째 항목\n- 둘째 항목",
    ],
    ids=["name-mention", "data-table", "closing-only", "list"],
)
def test_bodies_without_signature(body: str) -> None:
    assert signature_of(body) == ""


def test_anchor_rule_absorbs_table_rows_above_the_anchor() -> None:
    body = f"{BODY}\n\n{TABLE}"
    assert strip_signature(body, ("예시모빌리티",)) == BODY
