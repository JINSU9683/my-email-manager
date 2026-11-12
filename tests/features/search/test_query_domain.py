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
        "질문",
    )
    assert got == Rewrite("예산", ("budget", "비용", "cost"), Filters(None, "2026-03-01", ("박지훈",)))
    assert parse_rewrite("bad json", "원문") == Rewrite("원문")
    assert parse_rewrite("{}", "원문") == Rewrite("원문")
    assert parse_rewrite({"query": "x" * 2001}, "원문").query == "원문"
    assert parse_rewrite({"filters": {"from": "2026-04-01", "to": "2026-03-01"}}, "원문").filters == Filters()


def test_relative_dates_are_anchored_in_the_prompt() -> None:
    assert "2026-11-09" in rewrite_prompt(
        date(2026, 11, 9), default_stages()["query_rewrite"].system_prompt or ""
    )
    assert "추측하지" in rewrite_prompt(
        date(2026, 11, 9), default_stages()["query_rewrite"].system_prompt or ""
    )
    assert "2026-11-02~2026-11-08" in rewrite_prompt(
        date(2026, 11, 9), default_stages()["query_rewrite"].system_prompt or ""
    )
    assert "2025-12-29~2026-01-04" in rewrite_prompt(
        date(2026, 1, 5), default_stages()["query_rewrite"].system_prompt or ""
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
        "body": {"count": 1, "recall_at_10": 1.0, "mrr": 0.5},
        "english": {"count": 1, "recall_at_10": 0.0, "mrr": 0.0},
    }
    assert metrics([])["mrr"] == 0


def test_preview_offsets_are_plain_text_positions() -> None:
    result = preview("앞" * 200 + "Budget 검토", ["budget"])
    assert result["highlights"] == [[50, 56]]
    assert "Budget" in str(result["text"])
