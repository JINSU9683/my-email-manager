"""기간 인자 값 풀기: 달력 기간, 오늘부터 거꾸로 센 기간, 날짜·날짜 범위."""

from datetime import date

import pytest

from mailmgr.features.qa.domain.period import PeriodError, resolve_period

FRIDAY = date(2026, 9, 4)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("today", ("2026-09-04", "2026-09-04")),
        ("yesterday", ("2026-09-03", "2026-09-03")),
        ("this_week", ("2026-08-31", "2026-09-04")),
        ("last_week", ("2026-08-24", "2026-08-30")),
        ("this_month", ("2026-09-01", "2026-09-04")),
        ("last_month", ("2026-08-01", "2026-08-31")),
    ],
)
def test_named_calendar_periods_start_weeks_on_monday(value, expected):
    assert resolve_period(value, FRIDAY) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("-7D", ("2026-08-28", "2026-09-04")),
        ("-2W", ("2026-08-21", "2026-09-04")),
        ("-1M", ("2026-08-04", "2026-09-04")),
        ("-1d", ("2026-09-03", "2026-09-04")),
    ],
)
def test_relative_periods_run_from_that_day_back_to_today(value, expected):
    assert resolve_period(value, FRIDAY) == expected


def test_month_steps_clamp_to_the_last_day_of_a_shorter_month():
    assert resolve_period("-1M", date(2026, 3, 31)) == ("2026-02-28", "2026-03-31")
    assert resolve_period("last_month", date(2026, 1, 15)) == ("2025-12-01", "2025-12-31")


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2026-09-03", ("2026-09-03", "2026-09-03")),
        ("2026-09-01~2026-09-30", ("2026-09-01", "2026-09-30")),
        (" 2026-09-01 ~ 2026-09-30 ", ("2026-09-01", "2026-09-30")),
        ("2026-09-01~", ("2026-09-01", None)),
        ("~2026-08-31", (None, "2026-08-31")),
        (" Last_Week ", ("2026-08-24", "2026-08-30")),
    ],
)
def test_dates_and_ranges_are_inclusive_and_ignore_case_and_spaces(value, expected):
    assert resolve_period(value, FRIDAY) == expected


@pytest.mark.parametrize(
    "value",
    [
        "",
        "~",
        "next_week",
        "-0D",
        "-7Y",
        "7D",
        "-3651D",
        "-121M",
        "2026-02-30",
        "2026-09-30~2026-09-01",
        "9/1",
    ],
)
def test_unknown_or_reversed_values_are_rejected(value):
    with pytest.raises(PeriodError):
        resolve_period(value, FRIDAY)
