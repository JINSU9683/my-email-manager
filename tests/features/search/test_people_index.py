"""주소록 색인(person_index·person_fts·person_vec)과 사람 후보."""

from __future__ import annotations

import json
import sqlite3

from mailmgr.core.contacts import SignatureFields, signature_hash
from mailmgr.core.store import Store
from mailmgr.features.search.people import (
    PeopleMatcher,
    keyword_people,
    nearest_people,
    person_index_ready,
    person_vector_text,
)

from .conftest import FakeEmbedding, add_mail, indexer, run_index

SIG = "팀장 / 볼트모빌리티㈜ | 파워트레인개발실 PE팀"
LEE = "이수연 · 볼트모빌리티㈜ · 파워트레인개발실 PE팀 · 팀장"


def _person_mail(
    conn: sqlite3.Connection,
    mid: int,
    sender: tuple[str, str],
    to: tuple[str, str],
    *,
    signature: str = "",
    fields: SignatureFields | None = None,
    state: str = "indexed",
) -> None:
    add_mail(conn, mid, state)
    conn.execute(
        "UPDATE mail SET sender_name=?,sender_address=?,sent_at='2026-09-01T00:00:00Z' WHERE id=?",
        (*sender, mid),
    )
    conn.execute("INSERT INTO recipient(mail_id,seq,kind,name,address) VALUES (?,0,'to',?,?)", (mid, *to))
    for name, address in (sender, to):
        conn.execute(
            "INSERT INTO contact(address,names) VALUES (?,?) ON CONFLICT(address) DO NOTHING",
            (address, json.dumps([name], ensure_ascii=False)),
        )
    if signature:
        digest = signature_hash(signature)
        conn.execute(
            "INSERT INTO contact_signature(address,sig_hash,signature,last_at,mail_id)"
            " VALUES (?,?,?,'2026-09-01T00:00:00Z',?)",
            (sender[1], digest, signature, mid),
        )
        if fields is not None:
            conn.execute(
                "INSERT INTO signature_fields(sig_hash,org,dept,title,method,status,updated_at)"
                " VALUES (?,?,?,?,'llm','done','now') ON CONFLICT(sig_hash) DO UPDATE SET"
                " org=excluded.org,dept=excluded.dept,title=excluded.title",
                (digest, fields.org, fields.dept, fields.title),
            )


def _person_texts(fake: FakeEmbedding) -> list[str]:
    return [text for call in fake.calls for text in call if " · " in text or text in {"나", "이수연"}]


def test_vector_text_joins_non_empty_values() -> None:
    assert (
        person_vector_text("이수연", SignatureFields("볼트모빌리티㈜", "", "팀장"))
        == "이수연 · 볼트모빌리티㈜ · 팀장"
    )
    assert person_vector_text("나", SignatureFields()) == "나"


def test_index_run_builds_person_rows_from_contacts_and_fields(store: Store) -> None:
    with store.batch() as conn:
        _person_mail(conn, 1, ("이수연", "lee@x.example"), ("나", "me@x.example"), signature=SIG)
        _person_mail(conn, 2, ("외부", "out@y.example"), ("숨김", "hidden@y.example"), state="excluded")
    fake = FakeEmbedding()
    runner, _ = indexer(store, fake)
    run_index(runner)
    conn = store.writer
    assert person_index_ready(conn)
    assert {r[0] for r in conn.execute("SELECT address FROM person_index")} == {
        "lee@x.example",
        "me@x.example",
    }
    # 서명 칸 결과가 아직 없으면 규칙으로 나눈 칸을 쓴다.
    assert LEE in _person_texts(fake)


def test_unchanged_people_are_not_reembedded(store: Store) -> None:
    with store.batch() as conn:
        _person_mail(conn, 1, ("이수연", "lee@x.example"), ("나", "me@x.example"), signature=SIG)
    fake = FakeEmbedding()
    runner, _ = indexer(store, fake)
    run_index(runner)
    before = len(_person_texts(fake))
    run_index(runner)
    assert len(_person_texts(fake)) == before
    with store.batch() as conn:
        conn.execute(
            "INSERT INTO signature_fields(sig_hash,org,dept,title,method,status,updated_at)"
            " VALUES (?,'볼트모빌리티㈜','PE팀','책임','llm','done','now')",
            (signature_hash(SIG),),
        )
    run_index(runner)
    assert _person_texts(fake)[before:] == ["이수연 · 볼트모빌리티㈜ · PE팀 · 책임"]


def test_keyword_and_vector_candidates(store: Store) -> None:
    with store.batch() as conn:
        _person_mail(conn, 1, ("이수연", "suyeon.lee@x.example"), ("나", "me@x.example"), signature=SIG)
    fake = FakeEmbedding()
    runner, _ = indexer(store, fake)
    run_index(runner)
    conn = store.writer
    assert keyword_people(conn, "PE팀") == ["suyeon.lee@x.example"]
    assert keyword_people(conn, "suyeon") == ["suyeon.lee@x.example"]
    assert keyword_people(conn, "이수연") == ["suyeon.lee@x.example"]
    nearest = nearest_people(conn, fake.encode_query(LEE), limit=1)
    assert nearest[0][0] == "suyeon.lee@x.example" and nearest[0][1] < 0.01
    matcher = PeopleMatcher(conn, fake)
    assert matcher.keyword("팀장") == ["suyeon.lee@x.example"]
    assert matcher.similar(LEE, limit=1)[0][0] == "suyeon.lee@x.example"
    assert PeopleMatcher(conn, None).similar(LEE) == []


def test_unsigned_person_vector_text_uses_display_name_fields(store: Store) -> None:
    with store.batch() as conn:
        _person_mail(conn, 1, ("박지훈 책임매니저 (생산기술팀)", "p2@x.example"), ("나", "me@x.example"))
    fake = FakeEmbedding()
    runner, _ = indexer(store, fake)
    run_index(runner)
    assert "박지훈 책임매니저 (생산기술팀) · 생산기술팀 · 책임매니저" in _person_texts(fake)


def test_past_title_is_searchable_by_keyword(store: Store) -> None:
    with store.batch() as conn:
        me = ("나", "me@x.example")
        old, new = SignatureFields("", "시험팀", "과장"), SignatureFields("", "시험팀", "책임매니저")
        _person_mail(conn, 1, ("소은영", "doyun@x.example"), me, signature="옛 서명", fields=old)
        _person_mail(conn, 2, ("소은영", "doyun@x.example"), me, signature="새 서명", fields=new)
    fake = FakeEmbedding()
    runner, _ = indexer(store, fake)
    run_index(runner)
    assert keyword_people(store.writer, "과장") == ["doyun@x.example"]
    assert "소은영 · 시험팀 · 책임매니저" in _person_texts(fake)
