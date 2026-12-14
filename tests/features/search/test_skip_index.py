from __future__ import annotations

from mailmgr.app.assembly import pin_embedding
from mailmgr.core.file_skip import EMPTY_SKIP, SkipRule
from mailmgr.core.jobs import GpuLease, JobRunner, JobState
from mailmgr.core.store import Store, now_utc
from mailmgr.features.search.service import INDEX, IndexJob, chunk_text

from .conftest import FakeEmbedding, add_mail


def _add_attachment(
    store: Store,
    mid: int,
    ordinal: int,
    filename: str,
    text_md: str,
    description: str = "",
) -> str:
    digest = store.blobs.put((filename + text_md).encode())
    now = now_utc()
    with store.batch() as conn:
        conn.execute(
            "INSERT INTO attachment (mail_id, ordinal, filename, mime, size, blob_hash, method, is_inline)"
            " VALUES (?, ?, ?, 'application/octet-stream', 100, ?, 'file', 0)",
            (mid, ordinal, filename, digest),
        )
        conn.execute(
            "INSERT OR IGNORE INTO attachment_text"
            " (blob_hash, status, text_md, extractor, extractor_version, created_at)"
            " VALUES (?, 'done', ?, 'test', 1, ?)",
            (digest, text_md, now),
        )
        if description:
            conn.execute(
                "INSERT OR IGNORE INTO attachment_interpretation"
                " (blob_hash, status, description, created_at)"
                " VALUES (?, 'done', ?, ?)",
                (digest, description, now),
            )
    return digest


def _run_index(store: Store, embedding: FakeEmbedding, skip: SkipRule = EMPTY_SKIP) -> None:
    from mailmgr.features.triage.service import current_state

    job = IndexJob(
        embedding, current_state, pin_embedding, GpuLease({"embedding": embedding.unload}), skip=skip
    )
    runner = JobRunner(store, {INDEX: job})
    assert runner.run(runner.submit(INDEX)) == JobState.DONE


def _fts_attachments_hits(store: Store, term: str) -> int:
    return int(
        store.writer.execute(
            "SELECT COUNT(*) FROM mail_fts f JOIN fts_doc d ON d.docid=f.rowid"
            " WHERE d.live=1 AND mail_fts MATCH ?",
            (f"attachments:{term}",),
        ).fetchone()[0]
    )


def test_skipped_chunks_removed_next_index(store: Store) -> None:
    with store.batch() as conn:
        add_mail(conn, 1)
    h_xlsx = _add_attachment(store, 1, 0, "cost_sheet.xlsx", "xy999 금액확인", description="zz888 원가설명")
    h_txt = _add_attachment(store, 1, 1, "memo.txt", "aa111 일반메모", description="메모설명")

    embedding = FakeEmbedding()
    _run_index(store, embedding)

    # 거르기 전에는 xlsx 조각·메일 FTS·이름 색인에 모두 들어 있다.
    assert (
        store.writer.execute(
            "SELECT COUNT(*) FROM index_chunk WHERE owner_kind='attachment' AND owner_key=?", (h_xlsx,)
        ).fetchone()[0]
        > 0
    )
    assert _fts_attachments_hits(store, "xy999") == 1
    assert _fts_attachments_hits(store, "zz888") == 1
    assert (
        store.writer.execute("SELECT COUNT(*) FROM filename_index WHERE name='cost_sheet.xlsx'").fetchone()[0]
        == 1
    )

    # xlsx를 빼고 다시 색인하면 조각과 메일 attachments 칸의 글자·설명은 사라지고 이름 색인은 남는다.
    skip_xlsx = SkipRule(frozenset({"xlsx"}))
    _run_index(store, embedding, skip=skip_xlsx)

    assert (
        store.writer.execute(
            "SELECT COUNT(*) FROM index_chunk WHERE owner_kind='attachment' AND owner_key=?", (h_xlsx,)
        ).fetchone()[0]
        == 0
    )
    assert (
        store.writer.execute(
            "SELECT COUNT(*) FROM index_source WHERE owner_kind='attachment' AND owner_key=?", (h_xlsx,)
        ).fetchone()[0]
        == 0
    )
    assert (
        store.writer.execute(
            "SELECT COUNT(*) FROM index_chunk WHERE owner_kind='attachment' AND owner_key=?", (h_txt,)
        ).fetchone()[0]
        > 0
    )
    assert (
        store.writer.execute("SELECT COUNT(*) FROM filename_index WHERE name='cost_sheet.xlsx'").fetchone()[0]
        == 1
    )
    assert _fts_attachments_hits(store, "xy999") == 0
    assert _fts_attachments_hits(store, "zz888") == 0
    # 메일 조각은 chunk_text로도 정상 복원된다.
    mail_chunk_id = store.writer.execute(
        "SELECT id FROM index_chunk WHERE owner_kind='mail' AND owner_key='1' LIMIT 1"
    ).fetchone()[0]
    assert "프로젝트" in chunk_text(
        store.writer, mail_chunk_id, count_tokens=embedding.count_tokens, skip=skip_xlsx
    )


def test_reenabled_reindexed(store: Store) -> None:
    with store.batch() as conn:
        add_mail(conn, 1)
    h_xlsx = _add_attachment(store, 1, 0, "cost_sheet.xlsx", "xy999 금액확인")
    embedding = FakeEmbedding()

    _run_index(store, embedding, skip=SkipRule(frozenset({"xlsx"})))
    assert (
        store.writer.execute(
            "SELECT COUNT(*) FROM index_chunk WHERE owner_kind='attachment' AND owner_key=?", (h_xlsx,)
        ).fetchone()[0]
        == 0
    )

    _run_index(store, embedding, skip=EMPTY_SKIP)
    assert (
        store.writer.execute(
            "SELECT COUNT(*) FROM index_chunk WHERE owner_kind='attachment' AND owner_key=?", (h_xlsx,)
        ).fetchone()[0]
        > 0
    )
    assert _fts_attachments_hits(store, "xy999") == 1
