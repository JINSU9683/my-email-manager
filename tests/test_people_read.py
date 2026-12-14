"""인물 기본 카드·목록·주고받은 메일 읽기 시험."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from mailmgr.app.assembly import MIGRATIONS
from mailmgr.app.people_read import PeopleReader
from mailmgr.core.store import Store
from mailmgr.features.ingestion.contacts import refresh_contacts
from mailmgr.features.ingestion.normalize import NORMALIZER_VERSION
from mailmgr.features.interpretation.person_targets import detail_targets, direct_counts, is_automatic


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    s = Store(tmp_path / "data")
    s.migrate(MIGRATIONS)
    yield s
    s.close()


def _seed_mail(
    conn: sqlite3.Connection,
    mid: int,
    *,
    sender: tuple[str, str],
    to: tuple[tuple[str, str], ...] = (),
    cc: tuple[tuple[str, str], ...] = (),
    subject: str = "",
    date: str = "2026-08-01T09:00:00Z",
    thread_id: int | None = None,
    thread_title: str | None = None,
    state: str = "indexed",
    signature: str = "",
    is_restored: int = 0,
    has_card: bool = False,
) -> None:
    conn.execute(
        "INSERT INTO mail(id,subject,sender_name,sender_address,sent_at,received_at,is_restored,created_at)"
        " VALUES (?,?,?,?,?,?,?,?)",
        (mid, subject or f"제목 {mid}", sender[0], sender[1], date, date, is_restored, date),
    )
    conn.execute(
        "INSERT INTO mail_body(mail_id,body_source,new_body_md,signature_md,normalizer_version)"
        " VALUES (?,'plain',?,?,?)",
        (mid, "본문\n\n" + signature, signature, NORMALIZER_VERSION),
    )
    rows = [*(("to", *p) for p in to), *(("cc", *p) for p in cc)]
    for seq, (kind, name, addr) in enumerate(rows):
        conn.execute(
            "INSERT INTO recipient(mail_id,seq,kind,name,address) VALUES (?,?,?,?,?)",
            (mid, seq, kind, name, addr),
        )
    conn.execute(
        "INSERT INTO triage_result(mail_id,state,decided_by,decided_at) VALUES (?,?,?,?)",
        (mid, state, "rule", date),
    )
    if thread_id is not None:
        conn.execute(
            "INSERT OR IGNORE INTO thread(id,title,first_at,last_at) VALUES (?,?,?,?)",
            (thread_id, thread_title or subject or f"스레드 {thread_id}", date, date),
        )
        conn.execute(
            "INSERT INTO thread_member(mail_id,thread_id,link_basis,depth) VALUES (?,?,'new',0)",
            (mid, thread_id),
        )
        if has_card:
            conn.execute(
                "INSERT OR IGNORE INTO thread_card"
                "(thread_id,status,method,summary,input_hash,created_at)"
                " VALUES (?,'done','llm','요약','h',?)",
                (thread_id, date),
            )
    refresh_contacts(conn, mid)


def test_card_threads_only_sent(store: Store) -> None:
    me = frozenset({"me@x.example"})
    with store.batch() as conn:
        # 김도윤이 보낸 스레드 10 (2026-04 ~ 2026-06)
        _seed_mail(
            conn,
            1,
            sender=("김도윤", "kim@x.example"),
            to=(("나", "me@x.example"),),
            subject="오래된 스레드",
            date="2026-04-10T09:00:00Z",
            thread_id=10,
            has_card=True,
        )
        _seed_mail(
            conn,
            2,
            sender=("김도윤", "kim@x.example"),
            to=(("나", "me@x.example"),),
            subject="오래된 스레드",
            date="2026-06-15T09:00:00Z",
            thread_id=10,
        )
        # 김도윤이 보낸 스레드 20 (2026-09, 최근)
        _seed_mail(
            conn,
            3,
            sender=("김도윤", "kim@x.example"),
            cc=(("나", "me@x.example"),),
            subject="최근 스레드",
            date="2026-09-02T09:00:00Z",
            thread_id=20,
        )
        # 김도윤이 받기만 한 스레드 30 → 함께한 스레드에 들어가면 안 된다.
        _seed_mail(
            conn,
            4,
            sender=("나", "me@x.example"),
            to=(("김도윤", "kim@x.example"),),
            subject="받기만 한 스레드",
            date="2026-09-05T09:00:00Z",
            thread_id=30,
        )
        # 복원 메일 스레드 40 → 보낸 메일에서 제외된다.
        _seed_mail(
            conn,
            5,
            sender=("김도윤", "kim@x.example"),
            to=(("나", "me@x.example"),),
            subject="복원 스레드",
            date="2026-09-06T09:00:00Z",
            thread_id=40,
            is_restored=1,
        )

    reader = PeopleReader(store.writer, me, min_direct=5)
    card = reader.card("kim@x.example")
    assert card is not None
    assert card.first == "2026-04"
    assert card.last == "2026-09"
    assert card.summary.sent == 3
    assert card.summary.direct == 2
    assert card.thread_count == 2
    assert [(t.thread_id, t.start, t.end, t.has_card) for t in card.threads] == [
        (20, "2026-09", "2026-09", False),
        (10, "2026-04", "2026-06", True),
    ]
    # 주고받은 메일은 보낸 메일 + 받은 메일(복원 제외) 모두, 방향 표시 포함.
    mails, nxt = reader.mails("kim@x.example", None)
    assert nxt is None
    assert [(m.id, m.direction) for m in mails] == [
        (4, "received"),
        (3, "sent"),
        (2, "sent"),
        (1, "sent"),
    ]


def test_direct_count_any_of_my_addresses_case_insensitive(store: Store) -> None:
    my = frozenset({"Me.Primary@X.example", "me.alias@x.example"})
    with store.batch() as conn:
        for i in range(1, 4):
            _seed_mail(
                conn,
                i,
                sender=("이수연", "Suyeon@x.example"),
                to=(("나", "me.primary@x.example"),),
                date=f"2026-08-0{i}T09:00:00Z",
                thread_id=i,
            )
        for i in range(4, 6):
            _seed_mail(
                conn,
                i,
                sender=("이수연", "suyeon@x.example"),
                to=(("나", "ME.ALIAS@X.EXAMPLE"),),
                date=f"2026-08-0{i}T09:00:00Z",
                thread_id=i,
            )
        # 참조로만 보낸 메일은 direct에 세지 않는다.
        _seed_mail(
            conn,
            6,
            sender=("이수연", "suyeon@x.example"),
            cc=(("나", "me.primary@x.example"),),
            date="2026-08-06T09:00:00Z",
            thread_id=6,
        )
        # 내 두 주소가 모두 To에 있어도 1통으로 센다.
        _seed_mail(
            conn,
            7,
            sender=("이수연", "suyeon@x.example"),
            to=(("나1", "me.primary@x.example"), ("나2", "me.alias@x.example")),
            date="2026-08-07T09:00:00Z",
            thread_id=7,
        )

    counts = direct_counts(store.writer, my)
    assert counts == {"suyeon@x.example": 6}
    assert detail_targets(store.writer, my, min_direct=5) == ["suyeon@x.example"]
    reader = PeopleReader(store.writer, my, min_direct=5)
    card = reader.card("suyeon@x.example")
    assert card is not None
    assert card.summary.direct == 6
    assert card.summary.sent == 7


def test_no_profile_addresses_means_no_detail(store: Store) -> None:
    with store.batch() as conn:
        for i in range(1, 7):
            _seed_mail(
                conn,
                i,
                sender=("김도윤", "kim@x.example"),
                to=(("누군가", "other@x.example"),),
                date=f"2026-08-0{i}T09:00:00Z",
                thread_id=i,
            )

    assert direct_counts(store.writer, frozenset()) == {}
    assert detail_targets(store.writer, frozenset(), min_direct=5) == []
    reader = PeopleReader(store.writer, frozenset(), min_direct=5)
    items, _ = reader.list("", "direct", None)
    assert len(items) == 1
    assert items[0].address == "kim@x.example"
    assert items[0].direct == 0
    assert items[0].detail is False


def test_excluded_mail_leaves_card(store: Store) -> None:
    me = frozenset({"me@x.example"})
    with store.batch() as conn:
        _seed_mail(
            conn,
            1,
            sender=("김도윤", "kim@x.example"),
            to=(("나", "me@x.example"),),
            date="2026-08-01T09:00:00Z",
            thread_id=10,
        )
        _seed_mail(
            conn,
            2,
            sender=("김도윤", "kim@x.example"),
            to=(("나", "me@x.example"),),
            date="2026-08-02T09:00:00Z",
            thread_id=20,
        )
        # 2번 메일이 나중에 제외로 바뀐다.
        conn.execute(
            "INSERT INTO triage_override(mail_id,state,created_at)"
            " VALUES (2,'excluded','2026-08-03T00:00:00Z')"
        )

    reader = PeopleReader(store.writer, me, min_direct=5)
    card = reader.card("kim@x.example")
    assert card is not None
    assert card.summary.sent == 1
    assert card.summary.direct == 1
    assert [t.thread_id for t in card.threads] == [10]

    # 남은 1번 메일도 제외되면 기본 카드 대상에서 빠진다.
    with store.batch() as conn:
        conn.execute(
            "INSERT INTO triage_override(mail_id,state,created_at)"
            " VALUES (1,'excluded','2026-08-04T00:00:00Z')"
        )
    assert reader.card("kim@x.example") is None
    items, _ = reader.list("", "direct", None)
    assert items == []


def test_automatic_sender_not_detail(store: Store) -> None:
    me = frozenset({"me@x.example"})
    with store.batch() as conn:
        # 결재 알림형 주소: 모두 record_only로 22통
        for i in range(1, 23):
            _seed_mail(
                conn,
                i,
                sender=("전자결재", "approval@x.example"),
                to=(("나", "me@x.example"),),
                date=f"2026-08-{i:02d}T09:00:00Z",
                thread_id=i,
                state="record_only",
            )
        # noreply 주소: indexed여도 자동 발신
        for i in range(101, 108):
            _seed_mail(
                conn,
                i,
                sender=("알림", "no-reply-bot@x.example"),
                to=(("나", "me@x.example"),),
                date=f"2026-08-{i - 100:02d}T09:00:00Z",
                thread_id=i,
                state="indexed",
            )
        # 일반 동료: 5통 direct
        for i in range(201, 206):
            _seed_mail(
                conn,
                i,
                sender=("김도윤", "kim@x.example"),
                to=(("나", "me@x.example"),),
                date=f"2026-08-{i - 200:02d}T09:00:00Z",
                thread_id=i,
                state="indexed",
            )

    assert is_automatic(store.writer, "approval@x.example") is True
    assert is_automatic(store.writer, "no-reply-bot@x.example") is True
    assert is_automatic(store.writer, "kim@x.example") is False
    assert detail_targets(store.writer, me, min_direct=5) == ["kim@x.example"]

    reader = PeopleReader(store.writer, me, min_direct=5)
    approval = reader.card("approval@x.example")
    assert approval is not None
    assert approval.summary.direct == 22
    assert approval.summary.detail is False
    noreply = reader.card("no-reply-bot@x.example")
    assert noreply is not None
    assert noreply.summary.detail is False
