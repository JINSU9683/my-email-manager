from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from mailmgr.app.assembly import MIGRATIONS
from mailmgr.core.store import Store
from mailmgr.features.search.mailbox import MailboxIndexReader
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


def test_restored_mail_content_is_indexed_once_under_earliest_real_mail(store: Store) -> None:
    with store.batch() as conn:
        for mid, day in [(1, 20), (2, 10), (3, 10), (4, 5), (9, 1)]:
            add_mail(conn, mid, body="전달")
            conn.execute("UPDATE mail SET sent_at=? WHERE id=?", (f"2026-01-{day:02d}", mid))
        add_mail(conn, 5, body="전달")
        conn.execute("UPDATE mail SET is_restored=1 WHERE id=9")
        set_override(conn, 4, "excluded")
        for mid in [1, 2, 3, 4, 5]:
            add_quote(conn, mid, 9)
        add_quote(conn, 2, 9, seq=2)
    runner, _ = indexer(store, FakeEmbedding())
    run_index(runner)
    assert quote_owners(store.writer) == ["2"]

    with store.batch() as conn:
        set_override(conn, 2, "excluded")
    # 이미 색인된 다른 전달 메일도 이 묶음에서 인용을 넘겨받는다.
    jid = runner.submit(INDEX, {"mail_ids": [2]})
    assert runner.run(jid).value == "done"
    assert quote_owners(store.writer) == ["3"]


def test_restored_mail_is_not_indexed_and_old_rows_are_removed(store: Store) -> None:
    with store.batch() as conn:
        add_mail(conn, 1)
        add_mail(conn, 2, body=QUOTE)
    runner, _ = indexer(store, FakeEmbedding())
    run_index(runner)
    with store.batch() as conn:
        conn.execute("UPDATE mail SET is_restored=1 WHERE id=2")
        add_quote(conn, 1, 2)
        add_mail(conn, 3, body=QUOTE)
        conn.execute("UPDATE mail SET is_restored=1 WHERE id=3")
    run_index(runner)
    conn = store.writer
    assert [row[0] for row in conn.execute("SELECT owner_key FROM index_source")] == ["1"]
    assert [row[0] for row in conn.execute("SELECT DISTINCT mail_id FROM fts_doc WHERE live=1")] == [1]
    assert conn.execute("SELECT count(*) FROM chunk_vec").fetchone()[0] == 2
    assert MailboxIndexReader(conn).indexed(2, "indexed")  # 메일함의 '색인 전' 표시는 생기지 않는다.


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
        store.migrate([m for m in MIGRATIONS if m.namespace != "search" or m.version <= 9])
        with store.batch() as conn:
            add_mail(conn, 1, body="전달")
            add_mail(conn, 2)
            add_mail(conn, 3)
        fake = FakeEmbedding()
        runner, _ = indexer(store, fake)
        run_index(runner)
        conn = store.writer
        unchanged = tuple(conn.execute("SELECT * FROM index_source WHERE owner_key='2'").fetchone())
        chunk_id = conn.execute("SELECT id FROM index_chunk WHERE owner_key='2'").fetchone()[0]
        conn.execute("UPDATE mail SET is_restored=1 WHERE id=3")
        add_quote(conn, 1, 3)

        assert ("search", 10) in store.migrate(MIGRATIONS)
        fake.calls.clear()
        run_index(runner)
        assert fake.calls == [[f"프로젝트 1\n{LABEL}\n{HEADER}\n{QUOTE}"]]
        assert tuple(conn.execute("SELECT * FROM index_source WHERE owner_key='2'").fetchone()) == unchanged
        assert conn.execute("SELECT id FROM index_chunk WHERE owner_key='2'").fetchone()[0] == chunk_id
        assert conn.execute("SELECT 1 FROM index_source WHERE owner_key='3'").fetchone() is None

        fake.calls.clear()
        run_index(runner)
        assert fake.calls == []
        conn.execute("UPDATE body_block SET text_md=? WHERE mail_id=1", ("바뀐 인용 내용입니다.",))
        run_index(runner)
        assert fake.calls == [[f"프로젝트 1\n{LABEL}\n{HEADER}\n바뀐 인용 내용입니다."]]
