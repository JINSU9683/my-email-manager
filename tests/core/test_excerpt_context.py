import unicodedata

from mailmgr.core.markdown.excerpt import (
    excerpt_context,
    find_excerpt,
    locate_excerpt,
    quote_matches,
    split_sentences,
)


def test_short_reply_whole_body_counts() -> None:
    assert quote_matches("승인합니다.", "승인합니다.")
    assert quote_matches("  승인합니다.\n", "승인합니다.")
    assert not quote_matches("승인합니다. 다만 일정은 다시 봅시다.", "승인합니다.")
    assert not quote_matches("승인합니다.", "승인")
    assert not quote_matches("   ", "")


def test_locate_matches_find_excerpt_normalization() -> None:
    source = "| 항목 | 값 |\n|---|---|\n| **납품 수량** | 120대 |\n다음 줄"
    quote = "납품 수량 | 120대"
    assert not find_excerpt(source, quote)
    assert quote_matches(source, quote)
    located = locate_excerpt(source, quote)
    assert located is not None
    start, end = located
    assert "납품" in source[start:end] and "120대" in source[start:end]


def test_locate_ellipsis_and_nfd() -> None:
    source = "납품은 11월 20일로 확정되었습니다.\n검수는 그 다음 주에 진행합니다."
    quote = "납품은 11월 20일로 … 다음 주에 진행합니다."
    assert find_excerpt(source, quote)
    assert quote_matches(source, quote)
    located = locate_excerpt(source, quote)
    assert located is not None
    start, end = located
    assert source[start:end].startswith("납품은")
    assert source[start:end].endswith("진행합니다.")

    nfd_source = unicodedata.normalize("NFD", source)
    assert quote_matches(nfd_source, quote)
    nfd_located = locate_excerpt(nfd_source, quote)
    assert nfd_located is not None
    ns, ne = nfd_located
    assert "납품" in unicodedata.normalize("NFC", nfd_source[ns:ne])


def test_split_sentences_uses_newlines_and_list_items() -> None:
    text = "첫 문장입니다. 둘째\n- 목록 하나\n- 목록 둘"
    assert [text[a:b].strip() for a, b in split_sentences(text)] == [
        "첫 문장입니다.",
        "둘째",
        "- 목록 하나",
        "- 목록 둘",
    ]


def test_split_sentences_keeps_numbered_list_and_table_rows() -> None:
    text = "1. 첫 번째 항목입니다. 추가 설명\n| 항목 | 값 |\n| 납품 | 120대 |"
    parts = [text[a:b].strip() for a, b in split_sentences(text)]
    assert parts == ["1. 첫 번째 항목입니다.", "추가 설명", "| 항목 | 값 |", "| 납품 | 120대 |"]


def test_excerpt_context_two_sentences_each_side_within_limit() -> None:
    text = " ".join(f"문장{i}입니다." for i in range(1, 9))
    ctx = excerpt_context(text, "문장5입니다.")
    assert ctx is not None
    before, hit, after = ctx
    assert before.split() == ["문장3입니다.", "문장4입니다."]
    assert hit == "문장5입니다."
    assert after.split() == ["문장6입니다.", "문장7입니다."]
    assert len(before + hit + after) <= 600


def test_excerpt_context_trims_outside_first_when_over_limit() -> None:
    long_before = "앞" * 400 + "."
    mid = "핵심 근거 문장입니다."
    long_after = "뒤" * 400 + "."
    source = f"{long_before} {mid} {long_after}"
    ctx = excerpt_context(source, mid, limit=100)
    assert ctx is not None
    before, hit, after = ctx
    assert hit == mid
    assert len(before + hit + after) <= 100
    assert before.endswith(". ")
    assert after.startswith(" 뒤")


def test_excerpt_context_none_when_not_found() -> None:
    assert excerpt_context("납품 일정을 검토합니다.", "존재하지 않는 문장입니다.") is None
