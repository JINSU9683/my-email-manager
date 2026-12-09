"""날짜 해석기 하나(일반화 3단계): 모든 머리 날짜를 parse_when 한 곳에서 읽고, 범위 시각과 순서가
모호한 날짜는 후보로 남긴다(수집 설계 "4. 인용 분리")."""

from __future__ import annotations

from datetime import datetime

import pytest

from mailmgr.features.ingestion.domain.when import Alternative, When, parse_when, transport_offset

AT = datetime(2026, 11, 12, 13, 0)


@pytest.mark.parametrize(
    "value",
    [
        # 회의 일정 머리의 범위 시각: 앞 시각을 쓴다
        "2026년 11월 12일 목요일 오후 1:00-오후 2:30.",
        "2026년 11월 12일 목요일 오후 1:00~2:30",
        "2026-11-12 13:00~14:30",
        "Thursday, November 12, 2026 1:00 PM-2:30 PM",
        "Thursday, November 12, 2026 1:00 PM - 2:30 PM",
        "Thursday, 12 November 2026 13:00-14:30",
        "Thursday, November 12, 2026 1:00 PM – 2:30 PM (GMT+09:00)",
    ],
)
def test_range_uses_first_time(value: str) -> None:
    when = parse_when(value)
    assert when is not None
    assert when.local == AT


def test_range_keeps_offset_after_range() -> None:
    when = parse_when("Thursday, November 12, 2026 1:00 PM-2:30 PM (GMT+09:00)")
    assert when is not None and (when.local, when.offset) == (AT, 540)


@pytest.mark.parametrize(
    ("value", "primary", "swapped"),
    [
        ("11/9/2026 3:38 PM", datetime(2026, 11, 9, 15, 38), datetime(2026, 9, 11, 15, 38)),
        ("1/5/2026, 9:30:15 AM GMT+9", datetime(2026, 1, 5, 9, 30, 15), datetime(2026, 5, 1, 9, 30, 15)),
    ],
)
def test_slash_date_with_both_parts_under_13_keeps_swapped_candidate(
    value: str, primary: datetime, swapped: datetime
) -> None:
    when = parse_when(value)
    assert when is not None
    assert when.local == primary  # 미국식 월/일을 먼저 쓴다(기존 규칙)
    assert when.alternatives == (Alternative(swapped, "day_month"),)


@pytest.mark.parametrize(
    "value",
    [
        "13/11/2026 14:27",  # 첫 수가 12를 넘으면 일/월로 확정
        "11/13/2026 14:27",  # 둘째 수가 12를 넘으면 월/일로 확정
        "11/11/2026 14:27",  # 바꿔도 같다
        "08.11.2027 14:27",  # '.'은 유럽식 일.월.연으로 확정
        "2026-11-09 15:38",
        "Monday, November 9, 2026 3:38 PM",
    ],
)
def test_unambiguous_dates_have_no_candidates(value: str) -> None:
    when = parse_when(value)
    assert when is not None and when.alternatives == ()


def test_lost_header_without_ampm_keeps_12_hour_candidate() -> None:
    # 이름이 깨진 머리에서 오전·오후 표시도 깨졌으면 12시간 뒤 시각도 후보다(기존 규칙을 후보로 표현)
    when = parse_when("2027?? 11?? 9?? ???? 9:12", lost=True)
    assert when is not None
    assert when.local == datetime(2027, 11, 9, 9, 12)
    assert when.alternatives == (Alternative(datetime(2027, 11, 9, 21, 12), "hour_lost"),)
    assert parse_when("2027?? 11?? 9?? 오후 9:12", lost=True) == When(datetime(2027, 11, 9, 21, 12))


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2026-01-05 오전 9:30", datetime(2026, 1, 5, 9, 30)),
        ("1/5/2026, 9:30:15 AM GMT+9", datetime(2026, 1, 5, 9, 30, 15)),
        ("2027-11-08 14:27:43", datetime(2027, 11, 8, 14, 27, 43)),
        ("2026-11-12 오후 1:00~2:30", AT),
    ],
)
def test_whole_reads_a_bare_timestamp(value: str, expected: datetime) -> None:
    when = parse_when(value, whole=True)
    assert when is not None and when.local == expected


@pytest.mark.parametrize(
    "value",
    [
        "회의 2027-11-08 오전 9:35",  # 앞에 다른 글
        "11/8/2027, 9:35 AM GMT+9 회의 시작",  # 뒤에 다른 글
        "11/8/2027, 9:35 AM GMT+15",  # 읽을 수 없는 시간대
        "2027-02-30 오전 9:35",  # 없는 날
        "영업팀",
    ],
)
def test_whole_rejects_annotations(value: str) -> None:
    assert parse_when(value, whole=True) is None


# ── 인용한 사람의 시간대 근거: 전송 헤더 Date 오프셋(2026-12-06 사용자 결정) ─────────────
@pytest.mark.parametrize(
    ("headers", "offset"),
    [
        ("Received: from a\r\nDate: Mon, 2 Mar 2026 18:00:00 +0100\r\nSubject: x", 60),
        ("Date: Fri, 21 Aug 2026 10:00:00 +0900", 540),
        ("Date: Mon, 17 Aug 2026 02:10:00 -0430 (VET)", -270),
        ("Subject: x\r\nDate:\r\n Tue, 01 Sep 2026 09:00:00 +0800", 480),  # 접힌 머리
        ("Subject: 날짜 없음", None),
        ("Date: 알 수 없음", None),
        ("Date: Mon, 2 Mar 2026 18:00:00 -0000", None),  # 시간대를 모른다는 표시(RFC 5322)
        ("", None),
    ],
)
def test_transport_offset(headers: str, offset: int | None) -> None:
    assert transport_offset(headers) == offset


@pytest.mark.parametrize(
    "value",
    [
        # 유럽 로캘 Outlook·메일 프로그램의 보낸 날짜(2026-12-09): 월·요일 이름만 다르고 규칙은 같다
        "Mittwoch, 22. Oktober 2025 09:25",
        "Mi., 22. Okt. 2025 um 09:25",
        "22. Oktober 2025 09:25 Uhr",
        "mercredi 22 octobre 2025 09:25",
        "22 oct. 2025 à 09:25",
        "miércoles, 22 de octubre de 2025 9:25",
        "22 de octubre de 2025 09:25",
    ],
)
def test_european_locale_dates(value: str) -> None:
    when = parse_when(value)
    assert when is not None and when.local == datetime(2025, 10, 22, 9, 25)


@pytest.mark.parametrize(
    ("value", "month"),
    [
        ("3. März 2026 10:00", 3),
        ("1 févr. 2026 10:00", 2),
        ("5 août 2026 10:00", 8),
        ("1 dic 2026 10:00", 12),
    ],
)
def test_european_month_names_with_accents(value: str, month: int) -> None:
    when = parse_when(value)
    assert when is not None and when.local.month == month


def test_unknown_foreign_word_still_rejects_date() -> None:
    # 모르는 낱말이 섞이면 지금처럼 날짜로 보지 않는다(잘못 읽어 엉뚱한 원본과 잇지 않게)
    assert parse_when("Projekt 22. Oktober 2025 09:25") is None
