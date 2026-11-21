import pytest

from mailmgr.features.qa.domain.text_grep import GrepError, GrepOptions, grep_text

TEXT = "\n".join(
    [
        "회의 안건",  # 1
        "펄스 폭 180 ms 설정",  # 2
        "주파수 20 kHz",  # 3
        "PULSE width 180ms 유지",  # 4
        "결론: 승인",  # 5
        "다음 회의 2026-03-12",  # 6
    ]
)


def run(pattern, **kw):
    return grep_text(TEXT, GrepOptions(pattern, **kw))


def lines_of(result):
    return [line for b in result.blocks for line in b.matched_lines]


def test_regex_matches_lines_and_blocks_are_original_text():
    result = run(r"180\s?ms")
    assert result.total == 2 and lines_of(result) == [2, 4]
    for block in result.blocks:
        assert TEXT[block.lo : block.hi] in TEXT and "180" in TEXT[block.lo : block.hi]
    assert result.blocks[0].lo == TEXT.index("펄스")


def test_ignore_case_fixed_strings_and_word():
    assert run("pulse").total == 0
    assert run("pulse", ignore_case=True).total == 1
    assert run("20 k", fixed_strings=True).total == 1
    assert run("(", fixed_strings=True).total == 0
    assert run("180", word=True).total == 1  # "180ms"는 낱말 경계가 아님
    assert run("^결론").total == 1 and run("승인$").total == 1


def test_invert_and_max_count_keep_total():
    assert run("회의", invert=True).total == 4
    result = run(".", max_count=2)
    assert result.total == 6 and lines_of(result) == [1, 2]


def test_context_lines_merge_into_one_block():
    result = run("주파수", before=1, after=1)
    (block,) = result.blocks
    assert (block.line, block.matched_lines) == (2, (3,))
    assert TEXT[block.lo : block.hi] == "펄스 폭 180 ms 설정\n주파수 20 kHz\nPULSE width 180ms 유지"
    merged = run("180", ignore_case=True, after=1)
    assert len(merged.blocks) == 1 and merged.blocks[0].matched_lines == (2, 4)


def test_count_and_only_matching():
    assert run(r"\d+", count=True).blocks == ()
    result = run(r"\d{4}-\d{2}-\d{2}", only_matching=True)
    assert result.only == ((6, "2026-03-12"),) and result.blocks == ()


def test_long_line_is_clipped_around_match():
    text = "가" * 2000 + "목표값 42" + "나" * 2000
    (block,) = grep_text(text, GrepOptions("목표값")).blocks
    assert text[block.lo : block.hi].startswith("가" * 300) and block.hi - block.lo < 700


def test_bad_regex_and_timeout_are_reported():
    with pytest.raises(GrepError, match="정규식 오류"):
        run("(")
    with pytest.raises(GrepError, match="너무 오래"):
        grep_text("x" * 5000, GrepOptions(r"(x+x+)+y"), timeout=0.05)
