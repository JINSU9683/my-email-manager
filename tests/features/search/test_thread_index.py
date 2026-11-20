from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path

import pytest

from mailmgr.app.assembly import MIGRATIONS
from mailmgr.core.embedding import ModelMismatch
from mailmgr.core.jobs import BatchContext
from mailmgr.core.store import Store
from mailmgr.features.search.query import SearchService
from mailmgr.features.search.service import clear_index

from .conftest import FakeEmbedding, add_mail, indexer, run_index


def add_card(
    conn: sqlite3.Connection, tid: int, mids: tuple[int, ...], *, status: str = "done", method: str = "llm"
) -> None:
    conn.execute("INSERT INTO thread(id,title) VALUES (?,?)", (tid, f"합성 검토 {tid}"))
    conn.execute(
        "INSERT INTO thread_card(thread_id,status,method,summary,input_hash,created_at)"
        " VALUES (?,?,?,'시험 승인 요약','card-hash','2026-02-01')",
        (tid, status, method),
    )
    for mid in mids:
        conn.execute(
            "INSERT INTO thread_member(mail_id,thread_id,link_basis) VALUES (?,?,'root')", (mid, tid)
        )
        conn.execute(
            "INSERT INTO thread_card_mail(thread_id,mail_id,line,role,body_hash)"
            " VALUES (?,?,?,'reply','hash')",
            (tid, mid, f"합성 메일 {mid} 기록"),
        )


def test_thread_vector_text_order_and_cut_from_oldest_lines_at_500_tokens() -> None:
    from mailmgr.features.search.domain.threads import THREAD_TOKENS, thread_input_hash, thread_vector_text

    def count(text: str) -> int:
        return len(text.split())

    oldest = " ".join(["오래된"] * 240)
    later = " ".join(["중간"] * 247)
    newest = " ".join(["최신"] * 249)
    kept = thread_vector_text("합성 제목", "합성 요약", [oldest, later, newest], count)
    assert THREAD_TOKENS == count(kept) == 500
    assert kept.splitlines() == ["합성 제목", "합성 요약", later, newest]
    assert thread_input_hash(kept) == hashlib.sha256(kept.encode()).hexdigest()
    assert count(thread_vector_text("말 " * 510, "요약", [], count)) <= 500


def test_sync_embeds_only_changed_cards_and_removes_gone_ones(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    with store.batch() as conn:
        for mid in (1, 2, 3, 4):
            add_mail(conn, mid)
        conn.execute("UPDATE mail SET sent_at='2026-01-02' WHERE id=1")
        conn.execute("UPDATE mail SET sent_at='2026-01-01' WHERE id=2")
        add_card(conn, 10, (1, 2))
        add_card(conn, 20, (3,))
        add_card(conn, 30, (4,))
        conn.execute("UPDATE thread_card SET detail='색인에서 뺄 상세' WHERE thread_id=10")
        conn.execute(
            "INSERT INTO thread_card_item(thread_id,seq,kind,text,mail_id,quote)"
            " VALUES (10,1,'decision','색인에서 뺄 결정',1,'지어낸 근거')"
        )
    fake = FakeEmbedding()
    runner, job = indexer(store, fake, batch_size=2)

    def authorize(action, table, column, database, source):
        if (action, table, column) == (sqlite3.SQLITE_READ, "thread_card", "detail"):
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    store.writer.set_authorizer(authorize)
    try:
        run_index(runner)
    finally:
        store.writer.set_authorizer(None)
    original = "합성 검토 10\n시험 승인 요약\n합성 메일 2 기록\n합성 메일 1 기록"
    assert any(original in call for call in fake.calls)
    assert all("색인에서 뺄 상세" not in text for call in fake.calls for text in call)
    unchanged = tuple(store.writer.execute("SELECT * FROM thread_index WHERE thread_id=30").fetchone())
    vector = store.writer.execute("SELECT embedding FROM thread_vec WHERE thread_id=30").fetchone()[0]

    fake.calls.clear()
    store.writer.execute("UPDATE thread_card SET detail='수정한 상세' WHERE thread_id=10")
    run_index(runner)
    assert fake.calls == []

    with store.batch() as conn:
        conn.execute("UPDATE thread_card_mail SET line='고친 회신 기록' WHERE mail_id=1")
        conn.execute("DELETE FROM thread_card WHERE thread_id=20")
    run_index(runner)
    changed = original.replace("합성 메일 1 기록", "고친 회신 기록")
    assert fake.calls == [[changed]]
    assert [
        row[0] for row in store.writer.execute("SELECT thread_id FROM thread_vec ORDER BY thread_id")
    ] == [
        10,
        30,
    ]
    rows = [tuple(row) for row in store.writer.execute("SELECT * FROM thread_index ORDER BY thread_id")]
    assert len(rows) == 2
    assert rows[0][:3] == (10, hashlib.sha256(changed.encode()).hexdigest(), fake.model_name)
    assert rows[1] == unchanged
    assert store.writer.execute("SELECT embedding FROM thread_vec WHERE thread_id=30").fetchone()[0] == vector

    fake.calls.clear()
    store.writer.execute("UPDATE thread_card SET summary='새 시험 승인' WHERE thread_id=10")
    prepare = job.prepare_batch

    def prepare_then_update(ctx: BatchContext, cursor: object) -> None:
        prepare(ctx, cursor)
        store.writer.execute("UPDATE thread_card SET summary='다른 시험 승인' WHERE thread_id=30")
        monkeypatch.setattr(job, "prepare_batch", prepare)

    monkeypatch.setattr(job, "prepare_batch", prepare_then_update)
    run_index(runner)
    assert fake.calls == [
        [changed.replace("시험 승인 요약", "새 시험 승인")],
        ["합성 검토 30\n다른 시험 승인\n합성 메일 4 기록"],
    ]


def test_rule_and_failed_cards_are_not_indexed(store: Store) -> None:
    with store.batch() as conn:
        for mid in (1, 2, 3):
            add_mail(conn, mid)
        add_card(conn, 10, (1,), method="rule")
        add_card(conn, 20, (2,), status="failed")
        add_card(conn, 30, (3,))
    fake = FakeEmbedding()
    runner, _ = indexer(store, fake)
    run_index(runner)
    assert [row[0] for row in store.writer.execute("SELECT thread_id FROM thread_index")] == [30]
    assert [row[0] for row in store.writer.execute("SELECT thread_id FROM thread_vec")] == [30]
    assert [text for call in fake.calls for text in call if "시험 승인 요약" in text] == [
        "합성 검토 30\n시험 승인 요약\n합성 메일 3 기록"
    ]


def test_clear_index_clears_thread_tables(store: Store) -> None:
    with store.batch() as conn:
        add_mail(conn, 1)
        add_card(conn, 10, (1,))
    fake = FakeEmbedding()
    run_index(indexer(store, fake)[0])
    assert store.writer.execute("SELECT count(*) FROM thread_vec").fetchone()[0] == 1
    with store.batch() as conn:
        clear_index(conn)
    assert store.writer.execute("SELECT count(*) FROM thread_vec").fetchone()[0] == 0
    assert store.writer.execute("SELECT count(*) FROM thread_index").fetchone()[0] == 0
    assert store.writer.execute("SELECT count(*) FROM thread_card").fetchone()[0] == 1


def test_embedding_model_mismatch_is_rejected(store: Store) -> None:
    with store.batch() as conn:
        add_card(conn, 10, ())
    fake = FakeEmbedding()
    runner, job = indexer(store, fake)
    run_index(runner)
    store.writer.execute("UPDATE thread_index SET embed_model='another'")
    fake.calls.clear()
    with pytest.raises(ModelMismatch, match="색인"):
        job.prepare_batch(BatchContext(store.writer, 1, {}), None)
    assert fake.calls == []


def test_store_before_migration_indexes_without_thread_index(tmp_path: Path) -> None:
    store = Store(tmp_path / "before-thread-index")
    try:
        store.migrate([m for m in MIGRATIONS if m.namespace != "search" or m.version < 9])
        with store.batch() as conn:
            add_mail(conn, 1)
            add_card(conn, 10, (1,))
        fake = FakeEmbedding()
        run_index(indexer(store, fake)[0])
        assert store.writer.execute("SELECT count(*) FROM index_chunk").fetchone()[0] == 1
        result = SearchService(fake).search(store.writer, "프로젝트", rewrite=False, rerank=False)
        assert result["mail_ids"] == [1]
        assert result["threads"] == []
        with store.batch() as conn:
            clear_index(conn)
    finally:
        store.close()
