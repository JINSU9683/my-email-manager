"""PT_STRING8 속성 디코딩: 사내 PC 메일에서 대량으로 나던 파서 오류(2026-11-30)의 회귀 시험."""

from __future__ import annotations

import codecs
import struct

import pytest

from mailmgr.features.ingestion.domain.props import (
    PR_INTERNET_CPID,
    PR_MESSAGE_CODEPAGE,
    PR_SUBJECT,
    PT_LONG,
    PT_STRING8,
    AttachmentBag,
    MessageBag,
    Prop,
    attachment_text,
    codec_for_codepage,
)


def _bag(data: bytes, codepage: int | None = None, tag: int = PR_MESSAGE_CODEPAGE) -> MessageBag:
    props = {PR_SUBJECT: Prop(PT_STRING8, data)}
    if codepage is not None:
        props[tag] = Prop(PT_LONG, struct.pack("<i", codepage))
    return MessageBag(props=props)


@pytest.mark.parametrize(
    "cp",
    [28591, 28592, 28605, 20932, 20936, 20949, 50220, 50221, 50222, 50225, 51932, 51936, 52936, 54936, 65000],
)
def test_codepage_without_cp_name_maps_to_real_codec(cp: int) -> None:
    # `cp28591` 같은 이름은 Python에 없어 LookupError로 메일 한 통이 통째로 실패했다
    codecs.lookup(codec_for_codepage(cp))


@pytest.mark.parametrize("cp", [0, 1200, 1201, 12345, -1])
def test_unknown_codepage_falls_back_to_default(cp: int) -> None:
    assert codec_for_codepage(cp) == "cp949"
    assert codec_for_codepage(cp, default="utf-8") == "utf-8"


def test_latin1_codepage_reads_subject() -> None:
    assert _bag("café".encode("latin-1"), 28591, PR_INTERNET_CPID).subject() == "café"


def test_unknown_codepage_does_not_raise() -> None:
    assert _bag("보고서".encode("cp949"), 1200).subject() == "보고서"


def test_utf8_bytes_under_wrong_codepage_fall_back_to_utf8() -> None:
    assert _bag("주간 보고".encode(), 20127).subject() == "주간 보고"


def test_cp949_bytes_under_wrong_codepage_fall_back_to_cp949() -> None:
    assert _bag("주간 보고".encode("cp949"), 65001).subject() == "주간 보고"


def test_missing_codepage_tries_utf8_then_cp949() -> None:
    assert _bag("회의록 공유".encode()).subject() == "회의록 공유"
    assert _bag("회의록 공유".encode("cp949")).subject() == "회의록 공유"


def test_undecodable_bytes_are_replaced_not_raised() -> None:
    assert _bag(b"ok \xff\xff", 20127).subject() is not None


def test_attachment_name_without_codec_uses_fallback_order() -> None:
    att = AttachmentBag(props={0x3707: Prop(PT_STRING8, "견적서.xlsx".encode())})
    assert attachment_text(att, 0x3707) == "견적서.xlsx"
