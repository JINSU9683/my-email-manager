from __future__ import annotations

from datetime import date

import pytest

from mailmgr.core.llm.defaults import default_stages
from mailmgr.features.search.domain.query import (
    Filters,
    Rewrite,
    SearchTuning,
    fold_threads,
    metrics,
    parse_rewrite,
    preview,
    recall_at_k,
    reciprocal_rank,
    rewrite_context,
    rewrite_prompt,
    rrf,
)


def test_rewrite_validates_each_field_independently() -> None:
    got = parse_rewrite(
        {
            "query": "예산",
            "variants": ["budget", "예산", "비용", "cost", "extra"],
            "filters": {"from": "2026-02-30", "to": "2026-03-01", "people": ["박지훈", 1]},
        },
        "3월 질문",
    )
    assert got == Rewrite("예산", ("budget", "비용", "cost"), Filters(None, "2026-03-01", ("박지훈",)))
    assert parse_rewrite("bad json", "원문") == Rewrite("원문")
    assert parse_rewrite("{}", "원문") == Rewrite("원문")
    assert parse_rewrite({"query": "x" * 2001}, "원문").query == "원문"
    assert parse_rewrite({"filters": {"from": "2026-04-01", "to": "2026-03-01"}}, "원문").filters == Filters()


def test_relative_dates_are_anchored_in_the_prompt() -> None:
    assert "2026-11-09" in rewrite_prompt(
        date(2026, 11, 9), default_stages()["query_rewrite"].system_prompt or "", "예산 검토"
    )
    assert "추측하지" in rewrite_prompt(
        date(2026, 11, 9), default_stages()["query_rewrite"].system_prompt or "", "예산 검토"
    )
    assert "2026-11-02~2026-11-08" in rewrite_prompt(
        date(2026, 11, 9), default_stages()["query_rewrite"].system_prompt or "", "지난주 예산 검토"
    )
    assert "2025-12-29~2026-01-04" in rewrite_prompt(
        date(2026, 1, 5), default_stages()["query_rewrite"].system_prompt or "", "last week budget"
    )
    assert "2026-11-02~2026-11-08" not in rewrite_prompt(date(2026, 11, 9), "custom instruction", "예산 검토")


@pytest.mark.parametrize(
    "question", ["예산 검토", "budget review", "게이트 드라이버 회의", "박지훈", "Alice"]
)
@pytest.mark.parametrize("nested", [True, False])
def test_rewrite_discards_unrequested_dates_and_preserves_people(question: str, nested: bool) -> None:
    fields = {"from": "2026-11-02", "to": "2026-11-08", "people": ["박지훈"]}
    response = {"filters": fields} if nested else fields
    assert parse_rewrite(response, question, today=date(2026, 11, 13)).filters == Filters(people=("박지훈",))


@pytest.mark.parametrize(
    "expression",
    [
        "지난주",
        "3월",
        "지난달",
        "어제",
        "2026-03",
        "last week",
        "March",
        "지난",
        "이번",
        "다음",
        "최근",
        "요즘",
        "그제",
        "그저께",
        "오늘",
        "내일",
        "올해",
        "작년",
        "재작년",
        "내년",
        "금주",
        "전주",
        "월",
        "주",
        "분기",
        "반기",
        "연말",
        "연초",
        "January",
        "February",
        "April",
        "May",
        "June",
        "July",
        "August",
        "September",
        "October",
        "November",
        "December",
        "Monday",
        "Tuesday",
        "Wednesday",
        "Thursday",
        "Friday",
        "Saturday",
        "Sunday",
        "today",
        "yesterday",
        "tomorrow",
        "week",
        "month",
        "year",
        "quarter",
        "recent",
        "last",
        "this",
        "next",
        "since",
        "until",
        "before",
        "after",
        "ago",
        "Q1",
        "1",
        "Jan.",
        "Mon.",
        "weeks",
        "recently",
    ],
)
def test_rewrite_preserves_model_dates_when_period_is_possible(expression: str) -> None:
    response = {"filters": {"from": "2026-03-01", "to": "2026-03-31", "people": ["박지훈"]}}
    assert parse_rewrite(response, f"{expression} 예산 검토").filters == Filters(
        "2026-03-01", "2026-03-31", ("박지훈",)
    )


@pytest.mark.parametrize(
    ("question", "last_week"),
    [
        ("예산 검토", False),
        ("3월 회의록", False),
        ("지난주 예산", True),
        ("지난 주 예산", True),
        ("LAST WEEK budget", True),
    ],
)
def test_context_only_explains_last_week_when_requested(question: str, last_week: bool) -> None:
    context = rewrite_context(date(2026, 11, 13), question)
    assert "2026-11-13" in context
    assert ("2026-11-02~2026-11-08" in context) is last_week
    assert ("지난주" in context) is last_week


@pytest.mark.parametrize(
    ("today", "question", "expected"),
    [
        # 주는 월~일. 오늘 2026-06-03(수).
        (date(2026, 6, 3), "이번 주 B샘플 납품 일정", "2026-06-01~2026-06-07"),
        (date(2026, 6, 3), "이번주 일정", "2026-06-01~2026-06-07"),
        (date(2026, 6, 3), "금주 일정", "2026-06-01~2026-06-07"),
        (date(2026, 6, 3), "this week schedule", "2026-06-01~2026-06-07"),
        (date(2026, 6, 7), "이번 주 일정", "2026-06-01~2026-06-07"),
        (date(2026, 6, 3), "다음 주 회의", "2026-06-08~2026-06-14"),
        (date(2026, 6, 3), "next week meeting", "2026-06-08~2026-06-14"),
        # 달의 N째 주: 그 달 첫 목요일이 든 주가 첫째 주. 2026-04-01은 수요일.
        (date(2026, 11, 14), "4월 둘째 주 냉각수 시험", "2026-04-06~2026-04-12"),
        (date(2026, 11, 14), "4월 첫째주 시험", "2026-03-30~2026-04-05"),
        (date(2026, 11, 14), "4월 2주차 시험", "2026-04-06~2026-04-12"),
        (date(2026, 11, 14), "6월 첫째 주 NVH 이슈", "2026-06-01~2026-06-07"),
        # 2026-05-01은 금요일: 첫 목요일 5/7이 든 주가 첫째 주.
        (date(2026, 11, 14), "5월 첫째 주 행사", "2026-05-04~2026-05-10"),
        (date(2026, 11, 14), "4월 마지막 주 보고", "2026-04-27~2026-05-03"),
        (date(2026, 11, 14), "2025년 4월 둘째 주", "2025-04-07~2025-04-13"),
    ],
)
def test_context_states_computed_week_ranges(today: date, question: str, expected: str) -> None:
    assert expected in rewrite_context(today, question)


def test_week_rule_is_in_the_default_prompt() -> None:
    prompt = default_stages()["query_rewrite"].system_prompt or ""
    assert "월요일" in prompt and "일요일" in prompt and "목요일" in prompt


@pytest.mark.parametrize(
    ("today", "question", "expected"),
    [
        (date(2026, 6, 3), "이번 주 B샘플 납품 일정", ("2026-06-01", "2026-06-07")),
        (date(2026, 11, 14), "4월 둘째 주 냉각수 유량별 온도 상승 시험", ("2026-04-06", "2026-04-12")),
        (date(2026, 6, 3), "다음 주 박지훈 회의", ("2026-06-08", "2026-06-14")),
    ],
)
def test_single_week_question_corrects_contradicting_model_dates(
    today: date, question: str, expected: tuple[str, str]
) -> None:
    response = {"query": "q", "filters": {"from": "2026-04-13", "to": "2026-04-19", "people": ["박지훈"]}}
    assert parse_rewrite(response, question, today=today).filters == Filters(*expected, ("박지훈",))


@pytest.mark.parametrize(
    "question", ["이번 주와 다음 주 일정 비교", "4월 둘째 주부터 셋째 주까지", "이번 주 월요일 회의"]
)
def test_ambiguous_week_questions_keep_model_dates(question: str) -> None:
    response = {"filters": {"from": "2026-04-13", "to": "2026-04-19"}}
    assert parse_rewrite(response, question, today=date(2026, 6, 3)).filters == Filters(
        "2026-04-13", "2026-04-19"
    )


def test_rrf_weights_and_deduplication() -> None:
    result = dict(rrf([([1, 1, 2], 1.0), ([2, 3], 0.7)], SearchTuning(rrf_k=60)))
    assert result[1] == pytest.approx(1 / 61)
    assert result[2] == pytest.approx(1 / 62 + 0.7 / 61)
    assert result[3] == pytest.approx(0.7 / 62)


def test_last_calendar_week_validation_preserves_people_and_ambiguous_ranges() -> None:
    response = {"query": "예산", "filters": {"from": "2026-11-09", "to": "2026-11-15", "people": ["박지훈"]}}
    today = date(2026, 11, 9)
    assert parse_rewrite(response, "지난주 박지훈 예산 메일", today=today).filters == Filters(
        "2026-11-02", "2026-11-08", ("박지훈",)
    )
    assert parse_rewrite(response, "지난주와 이번주 예산 비교", today=today).filters == Filters(
        "2026-11-09", "2026-11-15", ("박지훈",)
    )
    assert parse_rewrite("bad json", "지난주 예산", today=today) == Rewrite("지난주 예산")
    assert parse_rewrite(response, "지난주 월요일 예산", today=today).filters.from_date == "2026-11-09"


def test_fold_preserves_scores_and_does_not_group_unthreaded_mail() -> None:
    items = [
        {"mail_id": 1, "thread_id": 7},
        {"mail_id": 2, "thread_id": 7},
        {"mail_id": 3, "thread_id": None},
        {"mail_id": 4, "thread_id": None},
    ]
    folded = fold_threads(items)
    assert len(folded) == 3
    assert folded[0]["mail_id"] == 1 and folded[0]["more_in_thread"] == 1
    assert folded[0]["thread_matches"] == [items[1]]
    assert "thread_matches" not in items[0]


def test_metrics_use_hit_recall_and_mail_rank_before_folding() -> None:
    assert recall_at_k([1, 2], [2, 3]) == 1
    assert reciprocal_rank([1, 2], [2, 3]) == 0.5
    assert recall_at_k(list(range(1, 12)), [11]) == 0
    result = metrics([("body", [1, 2], [2]), ("english", [1], [3])])
    assert result["recall_at_10"] == 0.5 and result["mrr"] == 0.25
    assert result["by_type"] == {
        "body": {"count": 1, "recall_at_10": 1.0, "mrr": 0.5, "all_recall_at_10": 1.0, "coverage_at_10": 1.0},
        "english": {
            "count": 1,
            "recall_at_10": 0.0,
            "mrr": 0.0,
            "all_recall_at_10": 0.0,
            "coverage_at_10": 0.0,
        },
    }
    assert metrics([])["mrr"] == 0


def test_all_recall_and_coverage() -> None:
    from mailmgr.features.search.domain import query

    assert query.all_recall_at_k([5, 9, 7], [9, 7]) == 1.0
    assert query.all_recall_at_k([5, 9], [9, 7]) == 0.0
    assert query.coverage_at_k([5, 9], [9, 7]) == 0.5
    assert recall_at_k([5, 9], [9, 7]) == 1.0
    assert query.coverage_at_k([9, 9], [9, 9, 7]) == 0.5
    assert query.all_recall_at_k([9], []) == 0.0
    assert query.coverage_at_k([9], []) == 0.0
    assert query.all_recall_at_k([5, 9, 7], [9, 7], k=2) == 0.0
    assert query.coverage_at_k([5, 9, 7], [9, 7], k=2) == 0.5


def test_metrics_reports_multi_and_cross_thread_subsets() -> None:
    rows = [("body", [1], [1]), ("body", [2], [2, 3]), ("english", [4, 5], [4, 5])]
    result = metrics(rows, spans=[1, 1, 2])
    assert result["recall_at_10"] == 1.0 and result["mrr"] == 1.0
    assert result["all_recall_at_10"] == pytest.approx(2 / 3)
    assert result["coverage_at_10"] == pytest.approx(5 / 6)
    assert result["by_type"]["body"]["all_recall_at_10"] == 0.5
    assert result["by_type"]["body"]["coverage_at_10"] == 0.75
    assert result["multi"] == {
        "count": 2,
        "recall_at_10": 1.0,
        "mrr": 1.0,
        "all_recall_at_10": 0.5,
        "coverage_at_10": 0.75,
    }
    assert result["cross_thread"] == {
        "count": 1,
        "recall_at_10": 1.0,
        "mrr": 1.0,
        "all_recall_at_10": 1.0,
        "coverage_at_10": 1.0,
    }
    assert "cross_thread" not in metrics(rows)
    assert metrics([], spans=[])["cross_thread"]["count"] == 0
    assert metrics([("body", [1], [1, 1])])["multi"]["count"] == 0
    with pytest.raises(ValueError):
        metrics(rows, spans=[1])


def test_preview_offsets_are_plain_text_positions() -> None:
    result = preview("앞" * 200 + "Budget 검토", ["budget"])
    assert result["highlights"] == [[50, 56]]
    assert "Budget" in str(result["text"])


def test_preview_drops_markdown_escapes_and_rules() -> None:
    r"""2026-11-26 e2e: 미리보기에 Teams 초대 구분선 "\_\_\_…"과 "**[설계변경"이 그대로 보였다."""
    text = "EG250A 냉각 검토를 진행한다. " + r"\_" * 40 + " **[설계변경]** 상태 : 승인"
    result = preview(text, ["승인"])
    shown = str(result["text"])
    assert r"\_" not in shown and "**" not in shown and "___" not in shown
    assert "[설계변경] 상태 : 승인" in shown
    a, b = result["highlights"][0]
    assert shown[a:b] == "승인"
