from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from mailmgr.app.assembly import MIGRATIONS
from mailmgr.core.store import Store
from mailmgr.features.search.query import SearchService
from mailmgr.features.search.service import INDEX, StaleChunk, chunk_text
from mailmgr.features.triage.service import set_override

from .conftest import FakeEmbedding, add_mail, indexer, run_index

QUOTE = "극저온센서 납품일은 11월 20일로 확정되었습니다."
LABEL = "인용(원본이 메일함에 없음)"
HEADER = "From: 합성 발신자\nSent: 2026-01-01"


def add_quote(
    conn: sqlite3.Connection,
    mid: int,
    original: int | None = None,
    *,
    text: str = QUOTE,
    seq: int = 1,
    header: str = HEADER,
) -> None:
    conn.execute(
        "INSERT INTO body_block(mail_id,seq,kind,text_md,quoted_mail_id,quote_header)"
        " VALUES (?,?,'quote',?,?,?)",
        (mid, seq, text, original, header),
    )


def quote_owners(conn: sqlite3.Connection) -> list[str]:
    return [
        row[0]
        for row in conn.execute("SELECT owner_key FROM index_chunk WHERE part='quote' ORDER BY owner_key,seq")
    ]


def test_unlinked_quote_is_indexed_as_part_of_quoting_mail(store: Store) -> None:
    with store.batch() as conn:
        add_mail(conn, 1, body="전달")
        add_quote(conn, 1, text=QUOTE + "\n\n" + " ".join(f"검수{i}" for i in range(510)))
    fake = FakeEmbedding()
    run_index(indexer(store, fake)[0])
    conn = store.writer
    assert quote_owners(conn) == ["1", "1", "1"]
    assert fake.chunk_texts()[0] == f"프로젝트 1\n{LABEL}\n{HEADER}\n{QUOTE}"
    assert all(f"{LABEL}\n{HEADER}\n" in text for text in fake.chunk_texts())
    ids = conn.execute("SELECT id FROM index_chunk ORDER BY seq")
    assert [chunk_text(conn, row[0], count_tokens=fake.count_tokens) for row in ids] == fake.chunk_texts()
    result = SearchService(fake).search(conn, "극저온센서", mode="keyword", rewrite=False, rerank=False)
    (hit,) = result["items"]
    assert (hit["mail_id"], hit["subject"], hit["location"]["part"]) == (1, "프로젝트 1", "quote")
    assert hit["preview"]["text"] == QUOTE
    with store.batch() as conn:
        conn.execute("UPDATE body_block SET text_md=? WHERE mail_id=1", ("인용 수정",))
    with pytest.raises(StaleChunk):
        chunk_text(conn, hit["location"]["id"], count_tokens=fake.count_tokens)

    with store.batch() as conn:
        conn.execute("UPDATE mail SET subject=? WHERE id=1", ("긴 제목 " * 200,))
    fake.calls.clear()
    run_index(indexer(store, fake)[0])
    assert f"\n{LABEL}\n{HEADER}\n인용 수정" in fake.chunk_texts()[0]


def test_carrier_with_ten_restored_mails_indexes_each_body_separately(store: Store) -> None:
    with store.batch() as conn:
        add_mail(conn, 1, body="전달")
        add_mail(conn, 2, body="다른 전달")
        conn.execute("UPDATE mail SET sent_at='2026-01-18' WHERE id=1")
        conn.execute("UPDATE mail SET sent_at='2026-01-17' WHERE id=2")
        conn.execute("INSERT INTO thread(id) VALUES(40)")
        for mid in range(10, 20):
            add_mail(conn, mid, body=f"{QUOTE} 검수번호 A-{mid}로 등록해 주세요.")
            conn.execute("UPDATE mail SET is_restored=1 WHERE id=?", (mid,))
            if mid == 10:
                add_quote(conn, 2, mid, seq=1)
            add_quote(conn, 1 if mid < 19 else 10, mid, seq=mid)
        conn.executemany(
            "INSERT INTO thread_member(mail_id,thread_id,link_basis) VALUES (?,40,'root')",
            [(1,), (2,), *((mid,) for mid in range(10, 20))],
        )
    fake = FakeEmbedding()
    runner, _ = indexer(store, fake)
    run_index(runner)
    conn = store.writer
    assert quote_owners(conn) == []
    assert {int(row[0]) for row in conn.execute("SELECT owner_key FROM index_chunk")} == set(range(10, 20))
    assert conn.execute("SELECT COUNT(*) FROM fts_doc WHERE live=1").fetchone()[0] == 12
    # contentless FTS에서 본문 열의 인용 핵심어가 carrier에 남았는지 확인한다.
    assert not conn.execute(
        "SELECT 1 FROM mail_fts JOIN fts_doc d ON d.docid=mail_fts.rowid"
        " WHERE mail_fts MATCH 'body:극저온센서' AND d.live=1 AND d.mail_id IN (1,2)"
    ).fetchone()
    result = SearchService(fake).search(conn, "극저온센서", mode="keyword", rewrite=False, rerank=False)
    assert set(result["mail_ids"]) == set(range(10, 20))
    (hit,) = result["items"]
    by_id = {item["mail_id"]: item for item in [hit, *hit["thread_matches"]]}
    assert by_id[10]["carrier_mail_id"] == by_id[19]["carrier_mail_id"] == 2
    assert by_id[11]["carrier_mail_id"] == 1


@pytest.mark.parametrize("mode", ["keyword", "vector"])
def test_restored_mail_uses_own_or_one_eligible_carriers_full_scope(store: Store, mode: str) -> None:
    with store.batch() as conn:
        add_mail(conn, 1, body="전달")
        add_mail(conn, 2, body="전달")
        add_mail(conn, 9, body=QUOTE)
        conn.execute("UPDATE mail SET is_restored=1 WHERE id=9")
        conn.executemany(
            "UPDATE mail SET sent_at=?, received_at=?,sender_address=? WHERE id=?",
            [
                ("2026-01-05", "2026-01-06", "carrier@example.com", 1),
                ("2026-01-02", "2026-01-04", "excluded@example.com", 2),
                ("2026-01-01", "2026-01-07", "original@example.com", 9),
            ],
        )
        add_quote(conn, 1, 9)
        add_quote(conn, 2, 9)
        set_override(conn, 2, "excluded")
    fake = FakeEmbedding()
    run_index(indexer(store, fake)[0])
    conn = store.writer

    def has_restored(day: str, person: str, cutoff: str | None = None) -> bool:
        response = SearchService(fake, cutoff=lambda: cutoff).search(
            conn,
            "극저온센서",
            mode=mode,
            rewrite=False,
            rerank=False,
            filters={"from": day, "to": day, "people": [person]},
        )
        assert response["people"][0]["found"]
        return 9 in response["mail_ids"]

    assert has_restored("2026-01-01", "original@example.com")
    assert not has_restored("2026-01-07", "original@example.com")
    assert has_restored("2026-01-06", "carrier@example.com", "2026-01-03")
    assert not has_restored("2026-01-06", "original@example.com")
    assert not has_restored("2026-01-04", "excluded@example.com")
    assert not has_restored("2026-01-01", "original@example.com", "2026-01-03")
    assert not has_restored("2026-01-06", "carrier@example.com", "2026-01-07")

    with store.batch() as conn:
        set_override(conn, 9, "excluded")
    assert not has_restored("2026-01-06", "carrier@example.com")


@pytest.mark.parametrize("mode", ["keyword", "vector"])
def test_mail_ids_prefilter_allows_restored_by_carrier(store: Store, mode: str) -> None:
    with store.batch() as conn:
        add_mail(conn, 1, body="전달")
        add_mail(conn, 2, body="다른 전달")
        add_mail(conn, 9, body=QUOTE)
        conn.execute("UPDATE mail SET is_restored=1 WHERE id=9")
        add_quote(conn, 1, 9)
    fake = FakeEmbedding()
    run_index(indexer(store, fake)[0])
    search = SearchService(fake)

    def matches(mail_ids: set[int]) -> list[int]:
        return search.search(
            store.writer, "극저온센서", mail_ids=mail_ids, mode=mode, rewrite=False, rerank=False
        )["mail_ids"]

    assert 9 in matches({1})
    assert 9 not in matches({2})


def test_quotes_with_original_in_mailbox_stay_out_of_index(store: Store) -> None:
    with store.batch() as conn:
        add_mail(conn, 1, body="전달")
        add_mail(conn, 2, body=QUOTE)
        add_quote(conn, 1, 2)
        add_quote(conn, 1, text="비연결 인용문입니다.", seq=2)
    fake = FakeEmbedding()
    run_index(indexer(store, fake)[0])
    assert quote_owners(store.writer) == ["1"]
    assert sum(QUOTE in text for text in fake.chunk_texts()) == 1
    result = SearchService(fake).search(
        store.writer, "극저온센서", mode="keyword", rewrite=False, rerank=False
    )
    assert [hit["mail_id"] for hit in result["items"]] == [2]


def test_index_version_reindexes_only_affected_mails(tmp_path: Path) -> None:
    with closing(Store(tmp_path / "data")) as store:
        store.migrate([m for m in MIGRATIONS if m.namespace != "search" or m.version <= 11])
        with store.batch() as conn:
            add_mail(conn, 1, body="전달")
            add_quote(conn, 1)
            add_mail(conn, 2)
        fake = FakeEmbedding()
        runner, _ = indexer(store, fake)
        run_index(runner)
        conn = store.writer
        unchanged = tuple(conn.execute("SELECT * FROM index_source WHERE owner_key='2'").fetchone())
        chunk_id = conn.execute("SELECT id FROM index_chunk WHERE owner_key='2'").fetchone()[0]
        assert quote_owners(conn) == ["1"]
        with store.batch() as conn:
            add_mail(conn, 3, body=QUOTE)
            conn.execute("UPDATE mail SET is_restored=1 WHERE id=3")
            conn.execute("UPDATE body_block SET quoted_mail_id=3 WHERE mail_id=1 AND kind='quote'")

        assert ("search", 12) in store.migrate(MIGRATIONS)
        assert (
            conn.execute(
                "SELECT mail_id FROM job_mail_done WHERE stage=? ORDER BY mail_id", (INDEX,)
            ).fetchall()[0][0]
            == 2
        )
        fake.calls.clear()
        jid = runner.submit(INDEX, {"mail_ids": [1]})
        assert runner.run(jid).value == "done"
        assert fake.calls == [[f"프로젝트 3\n{QUOTE}"]]
        assert quote_owners(conn) == []
        assert tuple(conn.execute("SELECT * FROM index_source WHERE owner_key='2'").fetchone()) == unchanged
        assert conn.execute("SELECT id FROM index_chunk WHERE owner_key='2'").fetchone()[0] == chunk_id
        assert conn.execute("SELECT 1 FROM index_source WHERE owner_key='3'").fetchone() is not None

        fake.calls.clear()
        run_index(runner)
        assert fake.calls == []
