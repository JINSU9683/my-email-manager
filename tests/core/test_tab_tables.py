"""평문 본문의 탭 표(HTML 표를 평문으로 바꾼 모양)를 Markdown 표로 바꾼다."""

from mailmgr.core.markdown import tab_tables


def test_tab_separated_rows_become_markdown_table() -> None:
    text = "자동 발송 경고입니다.\n항목\t내용\n장비명\tNAS-01\n사용량\t91%\n정리해 주세요."

    assert tab_tables(text) == (
        "자동 발송 경고입니다.\n\n"
        "| 항목 | 내용 |\n|---|---|\n| 장비명 | NAS-01 |\n| 사용량 | 91% |\n\n"
        "정리해 주세요."
    )


def test_single_tab_line_and_indented_lines_stay_text() -> None:
    text = "이름\t홍길동\n본문입니다.\n\t가상인 책임\n\t예시모빌리티㈜ | 품질팀"

    assert tab_tables(text) == text


def test_rows_with_different_cell_counts_are_separate_runs() -> None:
    text = "a\tb\nc\td\ne\tf\tg"

    assert tab_tables(text) == "| a | b |\n|---|---|\n| c | d |\n\ne\tf\tg"
