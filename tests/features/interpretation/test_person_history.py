"""인물 카드 이력 표 순수 로직 시험."""

from __future__ import annotations

from mailmgr.features.interpretation.domain.person_history import HistoryRow, SigPoint, history_rows


def test_history_rows_ignores_blank_title() -> None:
    points = [
        SigPoint("2025-04-10T09:00:00Z", "볼트모빌리티㈜", "파워트레인시험팀", "선임연구원", "김도윤"),
        SigPoint("2025-11-05T09:00:00Z", "볼트모빌리티㈜", "파워트레인시험팀", "", "김도윤"),
        SigPoint("2026-07-20T09:00:00Z", "볼트모빌리티㈜", "파워트레인시험팀", "선임연구원", "김도윤"),
        SigPoint("2026-08-03T09:00:00Z", "볼트모빌리티㈜", "파워트레인시험팀", "책임연구원", "김도윤"),
    ]
    assert history_rows(points) == [
        HistoryRow("2025-04", "2026-07", "김도윤", "볼트모빌리티㈜ 파워트레인시험팀", "선임연구원"),
        HistoryRow("2026-08", None, "김도윤", "볼트모빌리티㈜ 파워트레인시험팀", "책임연구원"),
    ]


def test_history_rows_joins_org_dept() -> None:
    points = [
        SigPoint("2025-05-01T09:00:00Z", "볼트모빌리티㈜", "파워트레인개발실 PE팀", "선임", "황은지"),
        SigPoint("2026-03-15T09:00:00Z", "볼트모빌리티㈜ 파워트레인개발실", "PE팀", "선임", "황은지"),
        SigPoint("2026-08-10T09:00:00Z", "볼트모빌리티㈜ | 파워트레인개발실 PE팀", "", "선임", "황은지"),
    ]
    rows = history_rows(points)
    assert len(rows) == 1
    assert rows[0].start == "2025-05"
    assert rows[0].end is None
    assert rows[0].title == "선임"


def test_history_rows_ignores_alternating_and_translation() -> None:
    # 영문 번역 서명이나 번갈아 쓴 서명은 변경으로 보지 않는다.
    points = [
        SigPoint("2025-04-01T00:00:00Z", "볼트모빌리티㈜", "PE팀", "책임연구원", "이수연"),
        SigPoint("2025-06-01T00:00:00Z", "Volt Mobility", "PE Team", "Principal Engineer", "Suyeon Lee"),
        SigPoint("2025-09-01T00:00:00Z", "볼트모빌리티㈜", "품질팀", "책임연구원", "이수연"),
        SigPoint("2025-11-01T00:00:00Z", "볼트모빌리티㈜", "PE팀", "책임연구원", "이수연"),
    ]
    rows = history_rows(points)
    assert len(rows) == 1
    assert rows[0].start == "2025-04"
    assert rows[0].end is None
    assert rows[0].team == "볼트모빌리티㈜ PE팀"
    assert rows[0].title == "책임연구원"


def test_history_rows_tracks_name_change_only_on_first_word() -> None:
    same = [
        SigPoint("2025-04-01T00:00:00Z", "볼트모빌리티㈜", "PE팀", "선임", "김도윤"),
        SigPoint("2025-08-01T00:00:00Z", "볼트모빌리티㈜", "PE팀", "선임", "김도윤 선임"),
    ]
    assert len(history_rows(same)) == 1

    changed = [
        SigPoint("2025-04-01T00:00:00Z", "볼트모빌리티㈜", "PE팀", "선임", "김민수"),
        SigPoint("2025-08-01T00:00:00Z", "볼트모빌리티㈜", "PE팀", "선임", "김도윤"),
    ]
    rows = history_rows(changed)
    assert [r.name for r in rows] == ["김민수", "김도윤"]
