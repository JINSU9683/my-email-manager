"""계산기: 허용 목록 밖의 식은 거부하고 날짜 도우미는 문서의 예와 같게 계산한다."""

import pytest

from mailmgr.features.qa.domain.calc import CalcError, evaluate, normalize, uses_date


@pytest.mark.parametrize(
    "expression,expected",
    [
        ("1,800,000 * 0.9", "1,620,000"),
        ("100 * 2.55%", "2.55"),
        ("(3 + 4) * 2 - 1", "13"),
        ("10 % 3", "1"),
        ("7 // 2", "3"),
        ("2 ** 10", "1,024"),
        ("-5 + +2", "-3"),
        ("1 / 3", "0.333333"),
        ("round(2 / 3, 2)", "0.67"),
        ("sum(1, 2, 3.5)", "6.5"),
        ("min(4, 2, 9) + max(1, 800)", "802"),
        ("abs(-12.5)", "12.5"),
        ('date("2026-06-09") + days(2)', "2026-06-11(목)"),
        ('date("2026-06-09") - weeks(1)', "2026-06-02(화)"),
        ('date("2026-06-18") - date("2026-06-09")', "9"),
        ('weekday(date("2026-06-09"))', "화요일"),
        ('next_weekday(date("2026-06-09"), "목")', "2026-06-11(목)"),
        ('next_weekday(date("2026-06-09"), "목", weeks_ahead=1)', "2026-06-18(목)"),
        ('next_weekday(date("2026-06-11"), "목요일")', "2026-06-18(목)"),
        ('next_weekday(date("2026-06-14"), "월", weeks_ahead=1)', "2026-06-15(월)"),
        ("days(3) + days(4)", "7일"),
    ],
)
def test_allowed_expressions(expression: str, expected: str) -> None:
    assert evaluate(expression) == expected


@pytest.mark.parametrize(
    "expression",
    [
        '__import__("os").system("x")',
        "open('a')",
        "x + 1",
        "(1).real",
        "[1, 2]",
        "[i for i in range(3)]",
        "lambda: 1",
        "'글자'",
        "1 if 1 else 2",
        "1 < 2",
        "2 ** 11",
        "10 ** 16",
        "1 / 0",
        "5 % 0",
        "True + 1",
        'date("2026-13-01")',
        'date("20260609")',
        'next_weekday(date("2026-06-09"), "금요일날")',
        'next_weekday(date("2026-06-09"), "목", weeks_ahead=5)',
        'next_weekday(date("2026-06-09"), "목", other=1)',
        "round(1.234, 9)",
        'date("2026-06-09") + 1',
        "sum()",
        "+".join(["1"] * 60),
        "1 +",
    ],
)
def test_rejected_expressions(expression: str) -> None:
    with pytest.raises(CalcError):
        evaluate(expression)


def test_number_notation_normalization() -> None:
    assert normalize("1,800,000 + 2,000") == "1800000 + 2000"
    # 세 자리 묶음이 아니면 쉼표를 그대로 둔다(함수 인자).
    assert normalize("round(1.5, 2)") == "round(1.5, 2)"
    assert normalize("50% * 3") == "(50/100) * 3"
    assert normalize("10%3") == "10%3"


def test_uses_date_only_for_date_calls() -> None:
    assert uses_date('date("2026-06-09") + days(2)')
    assert not uses_date("1 + 2")
    assert not uses_date("1 +")
