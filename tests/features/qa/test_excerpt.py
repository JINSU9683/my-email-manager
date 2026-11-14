import unicodedata

import pytest

from mailmgr.features.qa.domain.excerpt import find_excerpt


def test_ellipsis_pieces_in_order() -> None:
    source = "납품은 11월 20일로 확정되었습니다.\n검수는 그 다음 주에 진행합니다."
    assert find_excerpt(source, "납품은 11월 20일로 … 다음 주에 진행합니다.")
    assert find_excerpt(source, "납품은 11월 20일로 ... 다음 주에 진행합니다.")
    assert not find_excerpt(source, "다음 주에 진행합니다. … 납품은 11월 20일로")
    assert not find_excerpt(source, "납품은 11월 21일로 확정되었습니다.")


def test_whitespace_and_newlines_ignored() -> None:
    assert find_excerpt("납품은\n 11월\t20일로 확정되었습니다.", "납품은 11월 20일로 확정되었습니다.")


@pytest.mark.parametrize(("size", "valid"), [(7, False), (8, True), (300, True), (301, False)])
def test_length_bounds(size: int, valid: bool) -> None:
    assert find_excerpt("가" * 400, "가 " * size) == valid


def test_nfc_normalization() -> None:
    text = "확정된 납품 일자를 알려드립니다."
    assert find_excerpt(unicodedata.normalize("NFD", text), text)
    assert find_excerpt(text, unicodedata.normalize("NFD", text))


def test_empty_ellipsis_is_not_evidence() -> None:
    assert not find_excerpt("납품 일자는 아직 정하지 않았습니다.", "... ... ...")
