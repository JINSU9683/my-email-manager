"""가져오기 때 갱신하는 주소록(contact·contact_signature)."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from mailmgr.core.contacts import signature_hash
from mailmgr.core.jobs import JobRunner, JobState
from mailmgr.core.store import CORE_MIGRATIONS, Store
from mailmgr.features.ingestion.contacts import backfill_contacts, refresh_contacts
from mailmgr.features.ingestion.normalize import NORMALIZE, NORMALIZER_VERSION, NormalizeJob
from mailmgr.features.ingestion.schema import INGESTION_MIGRATIONS


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    s = Store(tmp_path / "data")
    s.migrate([*CORE_MIGRATIONS, *INGESTION_MIGRATIONS])
    yield s
    s.close()


def _mail(
    conn: sqlite3.Connection,
    mid: int,
    sender: tuple[str, str],
    *,
    to: tuple[tuple[str, str], ...] = (),
    cc: tuple[tuple[str, str], ...] = (),
    signature: str = "",
    date: str = "2026-09-01T00:00:00Z",
) -> None:
    conn.execute(
        "INSERT INTO mail(id,subject,sender_name,sender_address,sent_at,is_restored,created_at)"
        " VALUES (?,?,?,?,?,0,?)",
        (mid, f"제목 {mid}", sender[0], sender[1], date, date),
    )
    conn.execute(
        "INSERT INTO mail_body(mail_id,body_source,new_body_md,signature_md,normalizer_version)"
        " VALUES (?,'plain',?,?,?)",
        (mid, "본문\n\n" + signature, signature, NORMALIZER_VERSION),
    )
    rows = [*(("to", *p) for p in to), *(("cc", *p) for p in cc)]
    for seq, (kind, name, address) in enumerate(rows):
        conn.execute(
            "INSERT INTO recipient(mail_id,seq,kind,name,address) VALUES (?,?,?,?,?)",
            (mid, seq, kind, name, address),
        )


def _contacts(conn: sqlite3.Connection) -> dict[str, list[str]]:
    return {str(a): json.loads(n) for a, n in conn.execute("SELECT address,names FROM contact")}


def _signatures(conn: sqlite3.Connection) -> list[tuple[str, str, int]]:
    return [
        (str(r[0]), str(r[1]), int(r[2]))
        for r in conn.execute("SELECT address,sig_hash,mail_id FROM contact_signature ORDER BY address")
    ]


def test_sender_and_recipients_become_contacts(store: Store) -> None:
    with store.batch() as conn:
        _mail(
            conn,
            1,
            ("이수연", "Suyeon.Lee@X.example"),
            to=(("나", "me@x.example"),),
            cc=(("김", "kim@x.example"),),
        )
        refresh_contacts(conn, 1)
        assert _contacts(conn) == {
            "suyeon.lee@x.example": ["이수연"],
            "me@x.example": ["나"],
            "kim@x.example": ["김"],
        }


def test_names_are_ordered_by_use(store: Store) -> None:
    with store.batch() as conn:
        _mail(conn, 1, ("Lee", "lee@x.example"))
        _mail(conn, 2, ("이수연", "lee@x.example"))
        _mail(conn, 3, ("박", "p@x.example"), to=(("이수연", "lee@x.example"),))
        for mid in (1, 2, 3):
            refresh_contacts(conn, mid)
        assert _contacts(conn)["lee@x.example"] == ["이수연", "Lee"]


def test_own_signature_is_kept_with_latest_mail(store: Store) -> None:
    sig = "이수연 드림\n\n볼트모빌리티㈜ 파워트레인개발실 PE팀"
    with store.batch() as conn:
        _mail(conn, 1, ("이수연", "lee@x.example"), signature=sig, date="2026-08-01T00:00:00Z")
        _mail(conn, 2, ("이수연", "lee@x.example"), signature="  " + sig + " ", date="2026-09-01T00:00:00Z")
        refresh_contacts(conn, 2)
        refresh_contacts(conn, 1)
        assert _signatures(conn) == [("lee@x.example", signature_hash(sig), 2)]


def test_forwarded_signature_of_another_person_is_skipped(store: Store) -> None:
    with store.batch() as conn:
        _mail(
            conn,
            999,
            ("최민재", "minjae.choi@x.example"),
            signature="김도윤 드림\n\n볼트모빌리티㈜ 파워트레인시험팀",
        )
        refresh_contacts(conn, 999)
        assert _signatures(conn) == []
        assert "minjae.choi@x.example" in _contacts(conn)


def test_deleted_mail_drops_its_signature(store: Store) -> None:
    with store.batch() as conn:
        _mail(conn, 1, ("이수연", "lee@x.example"), signature="볼트모빌리티㈜ PE팀")
        refresh_contacts(conn, 1)
        conn.execute("DELETE FROM mail_body WHERE mail_id=1")
        conn.execute("DELETE FROM mail WHERE id=1")
        assert _signatures(conn) == []


def test_backfill_fills_existing_mails_once(store: Store) -> None:
    with store.batch() as conn:
        _mail(
            conn,
            1,
            ("이수연", "lee@x.example"),
            to=(("나", "me@x.example"),),
            signature="볼트모빌리티㈜ PE팀",
        )
        _mail(conn, 2, ("나", "me@x.example"), to=(("이수연", "lee@x.example"),))
    runner = JobRunner(store, {NORMALIZE: NormalizeJob(store.blobs)})
    assert runner.run(runner.submit(NORMALIZE)) == JobState.DONE
    conn = store.writer
    assert set(_contacts(conn)) == {"lee@x.example", "me@x.example"}
    assert len(_signatures(conn)) == 1
    with store.batch() as conn:
        assert backfill_contacts(conn) == 0
    assert len(_contacts(store.writer)) == 2


def test_first_at_tracks_earliest_use(store: Store) -> None:
    sig = "김도윤 드림\n\n볼트모빌리티㈜ 파워트레인시험팀 선임연구원"
    with store.batch() as conn:
        _mail(conn, 1, ("김도윤", "kim@x.example"), signature=sig, date="2026-04-10T09:00:00Z")
        _mail(conn, 2, ("김도윤", "kim@x.example"), signature=sig, date="2026-06-15T09:00:00Z")
        _mail(conn, 3, ("김도윤", "kim@x.example"), signature=sig, date="2026-08-20T09:00:00Z")
        # 마지막(3) → 가장 이름(1) → 가운데(2) 순으로 저장해도
        # first_at은 가장 이른 날짜, last_at은 가장 늦은 날짜다.
        refresh_contacts(conn, 3)
        refresh_contacts(conn, 1)
        refresh_contacts(conn, 2)
        row = conn.execute(
            "SELECT first_at, last_at, mail_id FROM contact_signature WHERE address='kim@x.example'"
        ).fetchone()
        assert row is not None
        assert row["first_at"] == "2026-04-10T09:00:00Z"
        assert row["last_at"] == "2026-08-20T09:00:00Z"
        assert int(row["mail_id"]) == 3


def test_backfill_first_at(tmp_path: Path) -> None:
    # 마이그레이션 11까지만 적용한 기존 DB에 서명과 메일을 넣고, 12를 적용하면 first_at이 채워진다.
    old_migrations = [m for m in INGESTION_MIGRATIONS if m.version <= 11]
    sig = "김도윤 드림\n\n볼트모빌리티㈜ 파워트레인시험팀 선임연구원"
    digest = signature_hash(sig)
    s = Store(tmp_path / "legacy")
    try:
        s.migrate([*CORE_MIGRATIONS, *old_migrations])
        with s.batch() as conn:
            _mail(conn, 1, ("김도윤", "kim@x.example"), signature=sig, date="2026-04-01T00:00:00Z")
            _mail(conn, 2, ("김도윤", "kim@x.example"), signature=sig, date="2026-07-01T00:00:00Z")
            _mail(conn, 3, ("박서연", "park@x.example"), signature="", date="2026-05-01T00:00:00Z")
            conn.execute(
                "INSERT INTO contact_signature(address,sig_hash,signature,last_at,mail_id)"
                " VALUES ('kim@x.example',?,?,?,2)",
                (digest, sig, "2026-07-01T00:00:00Z"),
            )
            # 본문 서명과 해시가 맞지 않아 메일에서 못 찾는 경우 last_at을 쓴다.
            conn.execute(
                "INSERT INTO contact_signature(address,sig_hash,signature,last_at,mail_id)"
                " VALUES ('park@x.example','missing-hash','박서연 팀장',?,3)",
                ("2026-05-01T00:00:00Z",),
            )
        s.migrate([*CORE_MIGRATIONS, *INGESTION_MIGRATIONS])
        rows = {
            str(r["address"]): (r["first_at"], r["last_at"])
            for r in s.writer.execute("SELECT address, first_at, last_at FROM contact_signature")
        }
        assert rows["kim@x.example"] == ("2026-04-01T00:00:00Z", "2026-07-01T00:00:00Z")
        assert rows["park@x.example"] == ("2026-05-01T00:00:00Z", "2026-05-01T00:00:00Z")
    finally:
        s.close()
