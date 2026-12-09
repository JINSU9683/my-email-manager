"""스레드 합치기 근거: 서명 없는 인용 인정과 가장 가까운 원본끼리 3일(설계 2026-12-09 결정 2·3)."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from mailmgr.core.store import CORE_MIGRATIONS, Store
from mailmgr.features.ingestion import merge
from mailmgr.features.ingestion.domain.same_send import Send, unique_send

T0 = datetime(2026, 3, 2, 0, 0, tzinfo=UTC)
PARK = ("박지훈", "park@example.test")
KIM = ("김도윤", "kim@example.test")
TITLE = "시료 측정 일정"
BODY = "내일 발송하는 시료 세트의 가공과 측정 일정을 확인해 주세요."
SIGNATURE = "박지훈 드림\n소재연구소 시험팀"


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    from mailmgr.features.ingestion.schema import INGESTION_MIGRATIONS

    store = Store(tmp_path)
    store.migrate([*CORE_MIGRATIONS, *INGESTION_MIGRATIONS])
    yield store.writer
    store.close()


def _mail(
    conn: sqlite3.Connection,
    mid: int,
    thread: int,
    at: datetime,
    sender: tuple[str, str],
    to: tuple[str, str],
    body: str,
    *,
    subject: str = TITLE,
    signature: str = "",
    quote: tuple[int, str] | None = None,
) -> None:
    if not conn.execute("SELECT 1 FROM thread WHERE id=?", (thread,)).fetchone():
        conn.execute(
            "INSERT INTO thread(id,conversation_key,title) VALUES (?,?,?)", (thread, f"k{thread}", TITLE)
        )
    conn.execute(
        "INSERT INTO mail(id,subject,sender_name,sender_address,sent_at,created_at) VALUES (?,?,?,?,?,?)",
        (mid, subject, *sender, at.isoformat(), T0.isoformat()),
    )
    conn.execute(
        "INSERT INTO mail_body(mail_id,body_source,new_body_md,signature_md,normalizer_version)"
        " VALUES (?,'html',?,?,1)",
        (mid, body, signature),
    )
    conn.execute("INSERT INTO recipient(mail_id,seq,kind,name,address) VALUES (?,0,'to',?,?)", (mid, *to))
    conn.execute("INSERT INTO thread_member(mail_id,thread_id,link_basis) VALUES (?,?,'new')", (mid, thread))
    if quote is not None:
        conn.execute(
            "INSERT INTO body_block(mail_id,seq,kind,text_md,quoted_mail_id) VALUES (?,0,'quote',?,?)",
            (mid, quote[1], quote[0]),
        )


def _reconcile(conn: sqlite3.Connection) -> list[tuple[int, int, str]]:
    merge.reconcile(conn, lambda _tid: None, lambda _old, _new: None)
    return [
        (int(r[0]), int(r[1]), str(r[2]))
        for r in conn.execute("SELECT source_id,representative_id,state FROM thread_merge ORDER BY id")
    ]


def _quoted_pair(conn: sqlite3.Connection, gap: timedelta, quoted: str, *, later: int = 0) -> None:
    """스레드 1은 박지훈의 원본(서명 포함)과 김도윤의 회신, 스레드 2는 김도윤이 원본을 인용한 새 메일."""
    _mail(conn, 1, 1, T0, PARK, KIM, f"{BODY}\n\n{SIGNATURE}", signature=SIGNATURE)
    last = T0 + timedelta(hours=1)
    _mail(conn, 2, 1, last, KIM, PARK, "확인했습니다.")
    if later:
        _mail(conn, 4, 1, T0 + timedelta(hours=later), KIM, PARK, "측정 결과를 공유합니다.")
    _mail(conn, 3, 2, last + gap, KIM, PARK, "다시 일정 확인 부탁드립니다.", quote=(1, quoted))


def test_quote_without_signature_is_evidence_and_merges(conn: sqlite3.Connection) -> None:
    _quoted_pair(conn, timedelta(hours=2), BODY)
    assert _reconcile(conn) == [(2, 1, "approved")]


def test_quote_with_signature_still_merges(conn: sqlite3.Connection) -> None:
    _quoted_pair(conn, timedelta(hours=2), f"{BODY}\n\n{SIGNATURE}")
    assert _reconcile(conn) == [(2, 1, "approved")]


def test_quote_with_other_text_is_not_evidence(conn: sqlite3.Connection) -> None:
    _quoted_pair(conn, timedelta(hours=2), "시료 세트의 가공 일정만 다시 알려 주세요.")
    assert _reconcile(conn) == []


@pytest.mark.parametrize(
    ("gap", "state"),
    [(timedelta(hours=71, minutes=59), "approved"), (timedelta(hours=72, minutes=1), "pending")],
)
def test_three_days_between_closest_originals(conn: sqlite3.Connection, gap: timedelta, state: str) -> None:
    # 시작 메일끼리는 gap+1시간이라 72시간을 넘어도 가장 가까운 원본끼리 잰다.
    _quoted_pair(conn, gap, BODY)
    assert _reconcile(conn) == [(2, 1, state)]


def test_overlapping_periods_have_no_gap(conn: sqlite3.Connection) -> None:
    # 스레드 2 메일은 스레드 1의 원본들과 각각 100시간 이상 떨어져 있지만 기간 안에 있다.
    _quoted_pair(conn, timedelta(hours=100), BODY, later=210)
    assert _reconcile(conn) == [(2, 1, "approved")]


def test_same_title_report_without_quotes_stays_separate(conn: sqlite3.Connection) -> None:
    for week in range(3):
        at = T0 + timedelta(days=7 * week)
        _mail(conn, 10 + week, 10 + week, at, PARK, KIM, f"{week + 1}주차 시험 진행 현황을 보고합니다.")
        _mail(conn, 20 + week, 10 + week, at + timedelta(hours=1), KIM, PARK, "확인했습니다.")
    assert _reconcile(conn) == []


def _send(body: str, signature: str = "", seconds: int = 0) -> Send:
    return Send(TITLE, *PARK, T0 + timedelta(seconds=seconds), body, signature)


def test_same_send_allows_missing_signature() -> None:
    original = _send(f"{BODY}\n\n{SIGNATURE}", SIGNATURE)
    assert unique_send(_send(BODY, seconds=60), [(1, original)]) == 1
    assert unique_send(original, [(2, _send(BODY, seconds=60))]) == 2


def test_same_send_without_signature_needs_meaningful_body() -> None:
    original = _send(f"넵\n\n{SIGNATURE}", SIGNATURE)
    assert unique_send(_send("넵"), [(1, original)]) is None


def test_same_send_ignoring_signature_still_needs_one_candidate() -> None:
    first = _send(f"{BODY}\n\n{SIGNATURE}", SIGNATURE)
    second = _send(f"{BODY}\n\n박지훈 드림", "박지훈 드림", seconds=120)
    assert unique_send(_send(BODY, seconds=60), [(1, first), (2, second)]) is None
