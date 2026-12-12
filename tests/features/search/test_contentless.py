from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from mailmgr.app.assembly import MIGRATIONS, pin_embedding
from mailmgr.core.jobs import BatchContext, JobState
from mailmgr.core.store import Store
from mailmgr.features.search.service import StaleChunk, chunk_text, clear_index
from mailmgr.features.triage.service import set_override

from .conftest import BODY, FakeEmbedding, add_attachment, add_mail, indexer, run_index


def matches(store: Store, term: str) -> list[int]:
    return [
        r[0]
        for r in store.writer.execute(
            "SELECT d.mail_id FROM mail_fts JOIN fts_doc d ON d.docid=mail_fts.rowid"
            " WHERE mail_fts MATCH ? AND d.live=1 ORDER BY d.mail_id",
            (term,),
        )
    ]


def test_assembly_matches_every_embedded_chunk_and_detects_stale_source(store: Store) -> None:
    with store.batch() as c:
        add_mail(c, 1, body=BODY + "\n\n" + "긴 문단 " * 600)
        add_attachment(c, 1)
    fake = FakeEmbedding()
    runner, _ = indexer(store, fake, tokenize=lambda x: x)
    run_index(runner)
    ids = [r[0] for r in store.writer.execute("SELECT id FROM index_chunk ORDER BY id")]
    assert [chunk_text(store.writer, cid, count_tokens=fake.count_tokens) for cid in ids] == fake.calls[0]
    with store.batch() as c:
        c.execute("UPDATE mail_body SET new_body_md='바뀐 원천'")
    with pytest.raises(StaleChunk, match="다시 색인"):
        chunk_text(store.writer, ids[0], count_tokens=fake.count_tokens)
    with store.batch() as c:
        c.execute("UPDATE attachment_text SET text_md='바뀐 파일'")
    with pytest.raises(StaleChunk):
        chunk_text(store.writer, ids[-1], count_tokens=fake.count_tokens)


def test_fts_replaces_rows_and_compacts_only_above_twenty_percent(store: Store) -> None:
    with store.batch() as c:
        for mid in range(1, 6):
            add_mail(c, mid, body=f"oldtoken{mid}")
    runner, job = indexer(store, FakeEmbedding(), tokenize=lambda x: x)
    run_index(runner)
    with store.batch() as c:
        c.execute("UPDATE mail_body SET new_body_md='newtoken1' WHERE mail_id=1")
    run_index(runner)
    c = store.writer
    assert matches(store, "oldtoken1") == []
    assert matches(store, "newtoken1") == [1]
    assert c.execute("SELECT count(*) FROM fts_doc WHERE live=0").fetchone()[0] == 1
    assert c.execute("SELECT docid FROM fts_doc WHERE mail_id=1 AND live=1").fetchone()[0] == 6
    with store.batch() as c:
        c.execute("UPDATE mail_body SET new_body_md='newtoken2' WHERE mail_id=2")
        c.execute("UPDATE mail_body SET new_body_md='newtoken3' WHERE mail_id=3")
    # 임계치를 넘겨도 마지막 묶음 전에는 재구성하지 않는다.
    job.batch_size = 1
    with store.batch() as c:
        result = job.run_batch(BatchContext(c, 0, {}), None)
        assert not result.done
        assert c.execute("SELECT count(*) FROM fts_doc WHERE live=0").fetchone()[0] == 2
    with store.batch() as c:
        assert job.run_batch(BatchContext(c, 0, {}), None).done
    job.finish()
    assert c.execute("SELECT count(*) FROM fts_doc WHERE live=0").fetchone()[0] == 0
    assert c.execute("SELECT count(*) FROM mail_fts").fetchone()[0] == 5
    for mid in range(1, 4):
        assert matches(store, f"oldtoken{mid}") == []
        assert matches(store, f"newtoken{mid}") == [mid]


@pytest.mark.parametrize("remove", [False, True])
def test_exclusion_or_deletion_marks_dead_without_deleting_fts_tokens(store: Store, remove: bool) -> None:
    with store.batch() as c:
        for mid in range(1, 7):
            add_mail(c, mid, body=f"uniquetoken{mid}")
    runner, _ = indexer(store, FakeEmbedding(), tokenize=lambda x: x)
    run_index(runner)
    with store.batch() as c:
        if remove:
            c.execute("DELETE FROM triage_override WHERE mail_id=1")
            c.execute("DELETE FROM mail_body WHERE mail_id=1")
            c.execute("DELETE FROM mail WHERE id=1")
        else:
            set_override(c, 1, "excluded")
    run_index(runner)
    assert matches(store, "uniquetoken1") == []
    assert store.writer.execute("SELECT live FROM fts_doc WHERE mail_id=1").fetchone()[0] == 0
    assert store.writer.execute("SELECT count(*) FROM mail_fts").fetchone()[0] == 6
    with store.batch() as c:
        clear_index(c)
    for table in ("fts_doc", "mail_fts", "index_source", "index_chunk", "chunk_vec"):
        assert store.writer.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0  # noqa: S608


def test_index_tables_do_not_store_source_copies(store: Store) -> None:
    markers = [
        "원문사본금지본문고유문자열",
        "원문사본금지첨부고유문자열",
        "원문사본금지첨부설명고유문자열",
        "원문사본금지스캔고유문자열",
        "원문사본금지스캔설명고유문자열",
        "원문사본금지그림글자고유문자열",
        "원문사본금지그림설명고유문자열",
    ]
    with store.batch() as c:
        add_mail(c, 1, body=BODY + markers[0])
        add_attachment(c, 1)
        c.execute("UPDATE attachment_text SET text_md=?", (markers[1],))
        c.execute(
            "INSERT INTO attachment_interpretation(blob_hash,status,description,created_at)"
            " VALUES (?,'done',?,'2026-01-01')",
            ("a" * 64, markers[2]),
        )
        add_mail(c, 2)
        add_attachment(c, 2, "b" * 64, "scan.pdf")
        c.execute(
            "UPDATE attachment_text SET status='no_text_layer',text_md='' WHERE blob_hash=?", ("b" * 64,)
        )
        c.execute(
            "INSERT INTO attachment_interpretation(blob_hash,status,scan_text,description,created_at)"
            " VALUES (?,'done',?,?,'2026-01-01')",
            ("b" * 64, markers[3], markers[4]),
        )
        c.execute("INSERT INTO body_image VALUES (1,1,?,'cid')", ("c" * 64,))
        c.execute("INSERT INTO image VALUES (?,'ok',640,480,0)", ("c" * 64,))
        c.execute(
            "INSERT INTO image_text(blob_hash,status,text_md,description,created_at)"
            " VALUES (?,'done',?,?,'2026-01-01')",
            ("c" * 64, markers[5], markers[6]),
        )
    runner, _ = indexer(store, FakeEmbedding())
    run_index(runner)
    c = store.writer
    assert c.execute("SELECT name FROM sqlite_master WHERE name='mail_fts_content'").fetchone() is None
    # FTS 내부의 토큰 역색인 표만 제외하고 모든 검색 소유 표를 검사한다.
    tables = [
        r[0]
        for r in c.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND"
            " (name LIKE 'index_%' OR name LIKE 'chunk_vec%' OR name LIKE 'mail_fts%' OR name='fts_doc')"
            " AND name NOT IN ('mail_fts_data','mail_fts_idx')"
        )
    ]
    for table in tables:
        dump = repr([tuple(r) for r in c.execute(f'SELECT * FROM "{table}"')])  # noqa: S608
        assert all(marker not in dump for marker in markers), table
    assert {r[1] for r in c.execute("PRAGMA table_info(index_chunk)")} >= {"part", "start", "end"}
    assert {r[0] for r in c.execute("SELECT DISTINCT part FROM index_chunk")} == {
        "mail_body",
        "attachment_text",
        "scan_text",
        "image_text",
    }


def test_v2_migration_discards_old_index_and_keeps_pinned_model(tmp_path: Path) -> None:
    old = Store(tmp_path / "upgrade")
    try:
        old.migrate([m for m in MIGRATIONS if m.namespace != "search" or m.version == 1])
        with old.batch() as c:
            pin_embedding(c, "pinned-model", 1024)
            c.execute("INSERT INTO index_source VALUES ('mail','1','hash','indexed','pinned-model','now')")
            c.execute(
                "INSERT INTO index_chunk(owner_kind,owner_key,seq,text,token_count,embed_model)"
                " VALUES ('mail','1',0,'old source copy',3,'pinned-model')"
            )
            c.execute("INSERT INTO mail_fts(rowid,body) VALUES (1,'old source copy')")
        assert ("search", 2) in old.migrate(MIGRATIONS)
        assert old.writer.execute("SELECT count(*) FROM index_source").fetchone()[0] == 0
        assert old.writer.execute("SELECT count(*) FROM mail_fts").fetchone()[0] == 0
        assert (
            old.writer.execute("SELECT value FROM setting WHERE key='embedding.model'").fetchone()[0]
            == '"pinned-model"'
        )
    finally:
        old.close()


def test_changed_separator_reindexes_shifted_positions_even_when_chunks_are_identical(store: Store) -> None:
    text = " ".join(["first"] * 500) + "\n\n" + " ".join(["second"] * 500)
    with store.batch() as c:
        add_mail(c, 1)
        add_attachment(c, 1)
        c.execute("UPDATE attachment_text SET text_md=?", (text,))
    fake = FakeEmbedding()
    runner, _ = indexer(store, fake, tokenize=lambda x: x)
    run_index(runner)
    old_ids = [r[0] for r in store.writer.execute("SELECT id FROM index_chunk WHERE owner_kind='attachment'")]
    before = fake.calls[0][1:]
    with store.batch() as c:
        c.execute("UPDATE attachment_text SET text_md=?", (text.replace("\n\n", "\n \n\n"),))
    with pytest.raises(StaleChunk):
        chunk_text(store.writer, old_ids[1], count_tokens=fake.count_tokens)
    run_index(runner)
    ids = [r[0] for r in store.writer.execute("SELECT id FROM index_chunk WHERE owner_kind='attachment'")]
    assert ids != old_ids
    assert [chunk_text(store.writer, cid, count_tokens=fake.count_tokens) for cid in ids] == before


def test_shared_unnamed_image_uses_first_mail_name_even_when_excluded(store: Store) -> None:
    with store.batch() as c:
        add_mail(c, 1, "excluded")
        add_mail(c, 2)
        for key in ("a" * 64, "b" * 64):
            c.execute("INSERT INTO image VALUES (?,'ok',640,480,0)", (key,))
            c.execute(
                "INSERT INTO image_text(blob_hash,status,text_md,description,created_at)"
                " VALUES (?,'done','그림 속 글자','내용 설명','2026-01-01')",
                (key,),
            )
        c.execute("INSERT INTO body_image VALUES (1,1,?,'cid')", ("a" * 64,))
        c.execute("INSERT INTO body_image VALUES (1,2,?,'cid')", ("b" * 64,))
        c.execute("INSERT INTO body_image VALUES (2,1,?,'cid')", ("b" * 64,))
    fake = FakeEmbedding()
    runner, _ = indexer(store, fake, tokenize=lambda x: x)
    run_index(runner)
    cid = store.writer.execute("SELECT id FROM index_chunk WHERE owner_kind='image'").fetchone()[0]
    assert chunk_text(store.writer, cid, count_tokens=fake.count_tokens) == fake.calls[0][-1]


def test_failed_keyword_compaction_rolls_back_entire_batch(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    with store.batch() as c:
        for mid in range(1, 7):
            add_mail(c, mid, body=f"oldtoken{mid}")
    fake = FakeEmbedding()
    runner, job = indexer(store, fake, tokenize=lambda x: x)
    run_index(runner)
    before = [tuple(r) for r in store.writer.execute("SELECT * FROM fts_doc")]
    with store.batch() as c:
        c.execute("UPDATE mail_body SET new_body_md='newtoken' WHERE mail_id IN (1,2)")

    # 다시 채우기는 고치지 않은 메일을 다시 분석하지 않으므로 그 메일을 옮겨 넣다가 실패시킨다.
    insert = job._insert_keywords

    def fail_on_unchanged_mail(conn: sqlite3.Connection, mid: int, row: tuple[str, ...]) -> None:
        if mid == 6:
            raise ValueError("재구성 실패")
        insert(conn, mid, row)

    monkeypatch.setattr(job, "_insert_keywords", fail_on_unchanged_mail)
    jid = runner.submit(job.kind)
    assert runner.run(jid) == JobState.FAILED
    assert [tuple(r) for r in store.writer.execute("SELECT * FROM fts_doc")] == before
    assert matches(store, "oldtoken1") == [1]
    assert matches(store, "oldtoken6") == [6]
    assert matches(store, "newtoken") == []
    monkeypatch.undo()
    assert runner.run(jid) == JobState.DONE
    assert matches(store, "oldtoken1") == []
    assert matches(store, "newtoken") == [1, 2]
    assert store.writer.execute("SELECT count(*) FROM fts_doc WHERE live=0").fetchone()[0] == 0
