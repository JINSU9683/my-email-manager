"""인용 머리글 날짜: 영어 날짜를 구성 요소로 읽고 시각 뒤의 시간대를 남긴다(수집 설계 "4. 인용 분리")."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from mailmgr.features.ingestion.domain.quote_boundary import split_text
from mailmgr.features.ingestion.domain.quotes import (
    Segment,
    parse_date,
    parse_datetime,
    parse_header,
)
from mailmgr.features.ingestion.normalize import NORMALIZER_VERSION, Normalizer

from ..viewer.test_viewer import env as env
from .test_quote_failures import capture

D = datetime(2027, 11, 8, 14, 27, 43)
M = datetime(2027, 11, 8, 14, 27)


@pytest.mark.parametrize(
    ("value", "expected", "offset"),
    [
        # 2026-12-02 사용자 요청: 미국식 순서 + 24시간제
        ("Monday, November 08, 2027 14:27:43", D, None),
        ("Monday, November 8, 2027 14:27", M, None),
        ("November 8, 2027 14:27:43", D, None),
        # 영국식 순서(기존)와 변형
        ("Monday, 08 November 2027 14:27:43", D, None),
        ("Monday, 8 November 2027 14:27", M, None),
        ("08 November 2027 14:27:43", D, None),
        ("Mon 08 November 2027 14:27:43", D, None),
        # 12시간제
        ("Monday, November 8, 2027 2:27:43 PM", D, None),
        ("Monday, 08 November 2027 2:27 p.m.", M, None),
        ("Mon., Nov. 8, 2027 2:27 pm", M, None),
        ("Monday, November 8, 2027 12:05 AM", datetime(2027, 11, 8, 0, 5), None),
        # 서수·at·쉼표
        ("November 8th, 2027 at 2:27 PM", M, None),
        ("Nov 8, 2027, 2:27 PM", M, None),
        ("Fri, Aug 14, 2026 at 4:50 PM", datetime(2026, 8, 14, 16, 50), None),
        # 시각 뒤 시간대
        ("Mon, 8 Nov 2027 14:27:43 +0900", D, 540),
        ("Mon, 08 Nov 2027 14:27:43 +0000 (UTC)", D, 0),
        ("8 Nov 2027 14:27:43 -0500", D, -300),
        ("Monday, November 8, 2027 14:27:43 (KST)", D, 540),
        ("Monday, November 8, 2027 14:27:43 (Korea Standard Time)", D, None),  # 괄호 속 글은 건너뛴다
        ("Monday, November 8, 2027 14:27:43 KST", D, 540),
        ("August 7, 2026 at 4:50:00 PM GMT+9", datetime(2026, 8, 7, 16, 50), 540),
        ("Monday, November 8, 2027 2:27 PM (GMT+09:00)", M, 540),
        ("Monday, November 8, 2027 14:27 UTC+05:30", M, 330),
        ("Monday, November 8, 2027 14:27 GMT", M, 0),
        # 숫자 날짜
        ("2027-11-08T14:27:43+09:00", D, 540),
        ("2027-11-08 14:27:43Z", D, 0),
        ("11/8/2027 2:27:43 PM", D, None),
        ("11/08/2027 14:27", M, None),
        ("13/11/2026 14:27", datetime(2026, 11, 13, 14, 27), None),
        ("08.11.2027 14:27", M, None),
        # 한국어·기존 모양은 그대로
        ("2027년 11월 8일 월요일 오후 2:27", M, None),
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
        "Monday 14:27",  # 날짜 없음
        "November 2027 14:27",  # 일 없음
        "Monday, November 8 14:27",  # 연도 없음
        "Meeting on November 8, 2027 at 14:27 in room 3",  # 다른 낱말
        "Monday, November 31, 2027 14:27",  # 없는 날
        "Monday, November 8, 2027 25:38",  # 없는 시각
        "Monday, November 8, 2027",  # 시각 없음
        "Monday, Smarch 8, 2027 14:27",  # 없는 달
        "알 수 없는 시각",
    ],
)
def test_not_a_header_date(value: str) -> None:
    assert parse_datetime(value) == (None, None)


def test_header_keeps_offset_and_us_order_restores() -> None:
    header = parse_header(
        "From: Kim <kim@test>\nSent: Monday, November 08, 2027 14:27:43\nTo: me@test\nSubject: 견적"
    )
    assert (header.sent_local, header.sent_offset) == (D, None)
    segs = split_text(
        "답장\n\nFrom: Kim <kim@test>\nSent: Mon, 8 Nov 2027 14:27:43 -0500\nTo: me@test\n\n인용"
    )
    assert segs[1].header is not None
    assert (segs[1].header.sent_local, segs[1].header.sent_offset) == (D, -300)


@pytest.mark.parametrize(
    "sender",
    [
        "문예시 <sender@example.test> (2027-11-08 오전 9:35)",
        "문예시 <sender@example.test> (11/8/2027, 9:35 AM GMT+9)",
    ],
)
def test_explicit_sent_date_precedes_sender_line_date(sender: str) -> None:
    header = parse_header(
        f"발신: {sender}\nSent: Monday, 8 November 2027 14:27:43 -0500\n수신: reader@example.test"
    )
    assert header.sender_name == "문예시"
    assert header.sender_address == "sender@example.test"
    assert (header.sent_local, header.sent_offset) == (D, -300)


@pytest.mark.parametrize("sent_line", ["Sent: 알 수 없음", "Sent:"])
def test_unreadable_sent_uses_valid_sender_line_date(sent_line: str) -> None:
    header = parse_header(f"From: Example <sender@example.test> (11/8/2027, 2:27:43 PM GMT+9)\n{sent_line}")
    assert (header.sent_local, header.sent_offset) == (D, 540)


def test_sender_line_date_preserves_recovered_lost_sent() -> None:
    header = parse_header(
        "From: Example <sender@example.test> (11/8/2027, 2:27 PM GMT+9)\n"
        "????(Sent): 2027?? 11?? 9?? ???? 9:12"
    )
    assert (header.sent_local, header.sent_offset) == (datetime(2027, 11, 9, 9, 12), None)
    assert [a.reason for a in header.sent_alternatives] == ["hour_lost"]


@pytest.mark.parametrize(
    ("suffix", "expected"),
    [
        ("2027-11-08 14:27:43", D),
        ("2027-11-08 오후 2:27:43 GMT+25:00", None),
        ("2027-11-08 오후 2:27:43 GMT+9:99", None),
        ("2027-02-30 오전 9:35", None),
    ],
)
def test_sender_address_survives_parenthesized_timestamp(suffix: str, expected: datetime | None) -> None:
    header = parse_header(f"From: Example <sender@example.test> ({suffix})")
    assert (header.sender_name, header.sender_address) == ("Example", "sender@example.test")
    assert (header.sent_local, header.sent_offset) == (expected, None)


def test_nondatetime_parenthesis_is_preserved_in_sender_name() -> None:
    header = parse_header("From: Example (영업팀) <sender@example.test>")
    assert (header.sender_name, header.sender_address) == ("Example (영업팀)", "sender@example.test")
    assert header.sent_local is None


@pytest.mark.parametrize(
    "sender",
    [
        "문예시 (2027-11-08 오전 9:35) <sender@example.test>",
        "문예시 <sender@example.test> (회의 2027-11-08 오전 9:35)",
        "문예시 <sender@example.test> (2027-02-30 오전 9:35)",
        "문예시 (11/8/2027, 9:35 AM GMT+15)",
        "문예시 (11/8/2027, 9:35 AM GMT+9 회의 시작)",
    ],
)
def test_sender_annotation_is_not_a_sent_date(sender: str) -> None:
    header = parse_header(f"발신: {sender}\n수신: reader@example.test\n제목: 정기 점검")
    assert header.sent_local is None


def test_stated_offset_finds_original_in_utc(env: tuple) -> None:
    # 해외 협력사 머리처럼 시간대가 적혀 있으면 PC 시간대(여기서는 UTC)가 아니라 그 오프셋으로 맞춘다.
    store = env[0]
    parent = store.writer.execute("SELECT * FROM mail WHERE id=?", (capture(env),)).fetchone()
    conn = store.writer
    original = conn.execute(
        "INSERT INTO mail(subject,sender_address,sent_at,created_at)"
        " VALUES ('견적','kim@test','2027-11-08T19:27:43Z','now')"
    ).lastrowid
    conn.execute(
        "INSERT INTO mail_body(mail_id,body_source,new_body_md,normalizer_version)"
        " VALUES (?,'plain','본문',?)",
        (original, NORMALIZER_VERSION),
    )
    normalizer = Normalizer(conn, store.blobs, local_tz=UTC)
    stated = parse_header("From: kim@test\nSent: Mon, 8 Nov 2027 14:27:43 -0500\nTo: me@test\nSubject: 견적")
    blocks = normalizer._resolve_quotes(parent, [Segment("quote", "다른 글", stated)])
    assert blocks[0].quoted_mail_id == original
    unstated = parse_header("From: kim@test\nSent: Mon, 8 Nov 2027 14:27:43\nTo: me@test\nSubject: 견적")
    blocks = normalizer._resolve_quotes(parent, [Segment("quote", "다른 글", unstated)])
    assert blocks[0].quoted_mail_id != original


def test_invalid_sender_offset_does_not_use_pc_timezone_to_link(env: tuple) -> None:
    store = env[0]
    conn = store.writer
    parent = conn.execute("SELECT * FROM mail WHERE id=?", (capture(env),)).fetchone()
    original = conn.execute(
        "INSERT INTO mail(subject,sender_address,sent_at,created_at)"
        " VALUES ('Sample','sender@example.test','2027-11-08T14:27:43Z','now')"
    ).lastrowid
    conn.execute(
        "INSERT INTO mail_body(mail_id,body_source,new_body_md,normalizer_version)"
        " VALUES (?,'plain','인용',?)",
        (original, NORMALIZER_VERSION),
    )
    normalizer = Normalizer(conn, store.blobs, local_tz=UTC)
    body = "\nTo: reader@example.test\nSubject: Sample"
    unstated = parse_header("From: Example <sender@example.test> (2027-11-08 14:27:43)" + body)
    invalid = parse_header("From: Example <sender@example.test> (2027-11-08 14:27:43 GMT+25:00)" + body)
    matched = normalizer._resolve_quotes(parent, [Segment("quote", "인용", unstated)])
    assert matched[0].quoted_mail_id == original
    assert normalizer._resolve_quotes(parent, [Segment("quote", "인용", invalid)])[0].quoted_mail_id is None


K = datetime(2026, 11, 26, 10, 58, 30)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        # 2026-12-02 사용자 요청: 시각을 "시·분·초" 글자로 쓴 한국어 날짜
        ("2026년 11월 26일 10:58:30", K),
        ("2026년 11월 26일 10시 58분 30초", K),
        ("2026년 11월 26일 목요일 10시 58분 30초", K),
        ("2026년 11월 26일 (목) 10시58분30초", K),
        ("2026년 11월 26일 오전 10시 58분", K.replace(second=0)),
        ("2026년 11월 26일 오후 10시 58분 30초", K.replace(hour=22)),
        ("2026년 11월 26일 오후 12시 5분", datetime(2026, 11, 26, 12, 5)),
        ("2026-11-26 10시 58분 30초", K),
        ("2026. 11. 26. 오후 3시 5분", datetime(2026, 11, 26, 15, 5)),
        ("2026/11/26 (목) 오전 10시 58분", K.replace(second=0)),
    ],
)
def test_korean_hour_minute_words(value: str, expected: datetime) -> None:
    assert parse_date(value) == expected


@pytest.mark.parametrize(
    "value",
    [
        "2026년 11월 26일 10시",  # 분 없음: 시각으로 보기에 모자란다
        "2026년 11월 26일 25시 10분",  # 없는 시각
        "2026년 11월 26일 10시 61분",
    ],
)
def test_korean_hour_words_need_valid_minutes(value: str) -> None:
    assert parse_date(value) is None


def test_korean_hour_words_in_header_and_wrote_line() -> None:
    header = parse_header(
        "보낸 사람: 김 <kim@test>\n보낸 날짜: 2026년 11월 26일 10시 58분 30초\n받는 사람: me@test"
    )
    assert header.sent_local == K
    segs = split_text("네.\n\n2026년 11월 26일 (목) 오전 10시 58분, 김민수 <kim@test>님이 작성:\n> 원문")
    assert segs[1].header is not None
    assert (segs[1].header.sender_address, segs[1].header.sent_local) == ("kim@test", K.replace(second=0))


@pytest.mark.parametrize("head", ["2026년 11월 26일", "2026년 11월 26일 목요일", "2026-11-26"])
@pytest.mark.parametrize("tail", ["10시", "오후", "10:", "님이 작성:"])
def test_long_gap_after_date_does_not_stall(head: str, tail: str) -> None:
    # 날짜 뒤 공백 정규식 두 개가 붙어 있어 공백이 긴 줄에서 제곱 시간이 걸렸다(2만 칸에 수 초, 2026-12-02).
    # 회귀가 시험 전체를 멈추지 않게 자식 프로세스에서 시간 한도로 잰다.
    import os
    import subprocess
    import sys

    script = (
        "import sys, time\n"
        "from mailmgr.features.ingestion.domain.quote_boundary import split_text\n"
        "from mailmgr.features.ingestion.domain.quotes import parse_date\n"
        "line = sys.argv[1] + ' ' * 20000 + sys.argv[2]\n"
        "started = time.perf_counter()\n"
        "parse_date(line)\n"
        "split_text('답장\\n\\n' + line + '\\n> 인용')\n"
        "print(f'{time.perf_counter() - started:.3f}')\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script, head, tail],
        capture_output=True,
        encoding="utf-8",
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert float(result.stdout.strip()) < 1.0


# v1.3.1 측정(2026-12-05): Apple Mail 한국어의 "…에 이름 이(가) 쓴 글:" 머리 줄이 새 본문 끝에 남았다.
@pytest.mark.parametrize(
    "line",
    [
        "2026. 8. 5. 오전 10:00에 가상인 이(가) 쓴 글:",
        "2026. 8. 5. 오전 10:00에 가상인 <sender@example.test> 이(가) 쓴 글:",
        "2026. 8. 5. 오전 10:00, 가상인 <sender@example.test> 작성:",
    ],
)
def test_apple_mail_korean_wrote_line_heads_the_quote(line: str) -> None:
    segs = split_text(f"확인했습니다.\n\n유경호 드림\n\n{line}\n\n> 인용 본문\n")
    assert [s.kind for s in segs] == ["new", "quote"]
    assert segs[0].text == "확인했습니다.\n\n유경호 드림"
    assert segs[1].header.sender_name == "가상인"
    assert segs[1].header.sent_local == datetime(2026, 8, 5, 10, 0)
    assert segs[1].text == "인용 본문"
