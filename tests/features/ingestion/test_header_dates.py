"""인용 머리글 날짜: 영어 날짜를 구성 요소로 읽고 시각 뒤의 시간대를 남긴다(수집 설계 "4. 인용 분리")."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from mailmgr.features.ingestion.domain.quotes import (
    Segment,
    parse_date,
    parse_datetime,
    parse_header,
    split_text,
)
from mailmgr.features.ingestion.normalize import NORMALIZER_VERSION, Normalizer

from ..viewer.test_viewer import env as env
from .test_quote_failures import capture

D = datetime(2026, 11, 9, 15, 38, 56)
M = datetime(2026, 11, 9, 15, 38)


@pytest.mark.parametrize(
    ("value", "expected", "offset"),
    [
        # 2026-12-02 사용자 요청: 미국식 순서 + 24시간제
        ("Monday, November 09, 2026 15:38:56", D, None),
        ("Monday, November 9, 2026 15:38", M, None),
        ("November 9, 2026 15:38:56", D, None),
        # 영국식 순서(기존)와 변형
        ("Monday, 09 November 2026 15:38:56", D, None),
        ("Monday, 9 November 2026 15:38", M, None),
        ("09 November 2026 15:38:56", D, None),
        ("Mon 09 November 2026 15:38:56", D, None),
        # 12시간제
        ("Monday, November 9, 2026 3:38:56 PM", D, None),
        ("Monday, 09 November 2026 3:38 p.m.", M, None),
        ("Mon., Nov. 9, 2026 3:38 pm", M, None),
        ("Monday, November 9, 2026 12:05 AM", datetime(2026, 11, 9, 0, 5), None),
        # 서수·at·쉼표
        ("November 9th, 2026 at 3:38 PM", M, None),
        ("Nov 9, 2026, 3:38 PM", M, None),
        ("Fri, Aug 14, 2026 at 4:50 PM", datetime(2026, 8, 14, 16, 50), None),
        # 시각 뒤 시간대
        ("Mon, 9 Nov 2026 15:38:56 +0900", D, 540),
        ("Mon, 09 Nov 2026 15:38:56 +0000 (UTC)", D, 0),
        ("9 Nov 2026 15:38:56 -0500", D, -300),
        ("Monday, November 9, 2026 15:38:56 (KST)", D, 540),
        ("Monday, November 9, 2026 15:38:56 (Korea Standard Time)", D, None),  # 괄호 속 글은 건너뛴다
        ("Monday, November 9, 2026 15:38:56 KST", D, 540),
        ("August 7, 2026 at 4:50:00 PM GMT+9", datetime(2026, 8, 7, 16, 50), 540),
        ("Monday, November 9, 2026 3:38 PM (GMT+09:00)", M, 540),
        ("Monday, November 9, 2026 15:38 UTC+05:30", M, 330),
        ("Monday, November 9, 2026 15:38 GMT", M, 0),
        # 숫자 날짜
        ("2026-11-09T15:38:56+09:00", D, 540),
        ("2026-11-09 15:38:56Z", D, 0),
        ("11/9/2026 3:38:56 PM", D, None),
        ("11/09/2026 15:38", M, None),
        ("13/11/2026 15:38", datetime(2026, 11, 13, 15, 38), None),
        ("09.11.2026 15:38", M, None),
        # 한국어·기존 모양은 그대로
        ("2026년 11월 9일 월요일 오후 3:38", M, None),
        ("26/8/13 오후 2:20 (GMT+09:00)", datetime(2026, 8, 13, 14, 20), 540),
    ],
)
def test_header_dates(value: str, expected: datetime, offset: int | None) -> None:
    assert parse_datetime(value) == (expected, offset)
    assert parse_date(value) == expected
    assert parse_date(value.replace(" ", "\xa0")) == expected  # HTML의 &nbsp;


@pytest.mark.parametrize(
    "value",
    [
        "Monday 15:38",  # 날짜 없음
        "November 2026 15:38",  # 일 없음
        "Monday, November 9 15:38",  # 연도 없음
        "Meeting on November 9, 2026 at 15:38 in room 3",  # 다른 낱말
        "Monday, November 31, 2026 15:38",  # 없는 날
        "Monday, November 9, 2026 25:38",  # 없는 시각
        "Monday, November 9, 2026",  # 시각 없음
        "Monday, Smarch 9, 2026 15:38",  # 없는 달
        "알 수 없는 시각",
    ],
)
def test_not_a_header_date(value: str) -> None:
    assert parse_datetime(value) == (None, None)


def test_header_keeps_offset_and_us_order_restores() -> None:
    header = parse_header(
        "From: Kim <kim@test>\nSent: Monday, November 09, 2026 15:38:56\nTo: me@test\nSubject: 견적"
    )
    assert (header.sent_local, header.sent_offset) == (D, None)
    segs = split_text(
        "답장\n\nFrom: Kim <kim@test>\nSent: Mon, 9 Nov 2026 15:38:56 -0500\nTo: me@test\n\n인용"
    )
    assert segs[1].header is not None
    assert (segs[1].header.sent_local, segs[1].header.sent_offset) == (D, -300)


def test_stated_offset_finds_original_in_utc(env: tuple) -> None:
    # 해외 협력사 머리처럼 시간대가 적혀 있으면 PC 시간대(여기서는 UTC)가 아니라 그 오프셋으로 맞춘다.
    store = env[0]
    parent = store.writer.execute("SELECT * FROM mail WHERE id=?", (capture(env),)).fetchone()
    conn = store.writer
    original = conn.execute(
        "INSERT INTO mail(subject,sender_address,sent_at,created_at)"
        " VALUES ('견적','kim@test','2026-11-09T20:38:56Z','now')"
    ).lastrowid
    conn.execute(
        "INSERT INTO mail_body(mail_id,body_source,new_body_md,normalizer_version)"
        " VALUES (?,'plain','본문',?)",
        (original, NORMALIZER_VERSION),
    )
    normalizer = Normalizer(conn, store.blobs, local_tz=UTC)
    stated = parse_header("From: kim@test\nSent: Mon, 9 Nov 2026 15:38:56 -0500\nTo: me@test\nSubject: 견적")
    blocks = normalizer._resolve_quotes(parent, [Segment("quote", "다른 글", stated)])
    assert blocks[0].quoted_mail_id == original
    unstated = parse_header("From: kim@test\nSent: Mon, 9 Nov 2026 15:38:56\nTo: me@test\nSubject: 견적")
    blocks = normalizer._resolve_quotes(parent, [Segment("quote", "다른 글", unstated)])
    assert blocks[0].quoted_mail_id != original
