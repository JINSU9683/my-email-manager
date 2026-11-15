import unicodedata

import pytest

from mailmgr.features.qa.domain.excerpt import find_excerpt, source_line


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


TABLE = "아래 표를 확인해 주세요.\n\n| **항목** | **내용** |\n|---|---|\n| 문서 번호 | DOC-TEST-2026-0001 |\n"
ROW = "점심 한 끼 한도 10,000원 20,000원 영수증 필요, 한도 안"
PLAIN = f"2. 식비 기준\n항목 이전 이후 증빙\n{ROW}\n"


def test_source_line_ignores_table_marks() -> None:
    assert not find_excerpt(TABLE, "문서 번호 DOC-TEST-2026-0001")
    assert source_line(TABLE, "문서 번호 DOC-TEST-2026-0001") == "| 문서 번호 | DOC-TEST-2026-0001 |"
    assert source_line(TABLE, "항목 내용 문서 번호 DOC-TEST-2026-0001") is None


def test_source_line_allows_skipped_cell_in_one_line() -> None:
    assert source_line(PLAIN, "점심한끼한도20,000원") == ROW
    assert source_line(PLAIN, "점심 한 끼 한도 … 20,000원") == ROW


def test_source_line_rejects_changed_or_cross_line_text() -> None:
    assert source_line(PLAIN, "점심 한 끼 한도 30,000원") is None
    assert source_line(PLAIN, "식비 기준 점심 한 끼 한도") is None
    assert source_line("납품은 11월 20일로 확정되었습니다.", "납품은 11월 21일로 확정되었습니다.") is None
    assert source_line(PLAIN, "한도 안 필요 영수증 20,000원") is None
    assert source_line(PLAIN, "20,000") is None


def test_table_header_only_for_body_rows():
    from mailmgr.features.qa.domain.excerpt import table_header

    source = "안내 문장입니다.\n\n| 항목 | 값 |\n|---|---|\n| 무게 | 12 kg |\n| 길이 | 3 m |\n"
    assert table_header(source, "| 길이 | 3 m |") == "| 항목 | 값 |"
    assert table_header(source, "길이 3 m") == "| 항목 | 값 |"
    assert table_header(source, "| 항목 | 값 |") is None
    assert table_header(source, "안내 문장입니다.") is None
