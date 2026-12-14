from __future__ import annotations

from mailmgr.app.assembly import pin_embedding
from mailmgr.core.events import MAIL_TRIAGED, publish
from mailmgr.core.jobs import GpuLease, JobRunner, JobState
from mailmgr.core.store import Store
from mailmgr.features.attachments.service import EXTRACT, ExtractJob
from mailmgr.features.search.query import SearchService
from mailmgr.features.search.service import INDEX, IndexJob, chunk_text
from mailmgr.features.triage.service import current_state, set_override

from ..attachments.archive_fixtures import make_zip
from .conftest import FakeEmbedding, add_mail


def _seed_zip_mail(store: Store, mid: int, filename: str, zbytes: bytes) -> str:
    h_zip = store.blobs.put(zbytes)
    with store.batch() as conn:
        add_mail(conn, mid)
        conn.execute(
            "INSERT INTO attachment (mail_id, ordinal, filename, mime, size, blob_hash, method, is_inline)"
            " VALUES (?, 0, ?, 'application/zip', ?, ?, 'file', 0)",
            (mid, filename, len(zbytes), h_zip),
        )
        publish(conn, MAIL_TRIAGED, {"mail_id": mid})
    runner = JobRunner(store, {EXTRACT: ExtractJob(store.blobs, current_state)})
    assert runner.run(runner.submit(EXTRACT)) == JobState.DONE
    return h_zip


def _run_index(store: Store, embedding: FakeEmbedding) -> None:
    job = IndexJob(embedding, current_state, pin_embedding, GpuLease({"embedding": embedding.unload}))
    runner = JobRunner(store, {INDEX: job})
    assert runner.run(runner.submit(INDEX)) == JobState.DONE


def test_member_text_found_by_search(store: Store) -> None:
    zbytes = make_zip([("견적서.txt", "특수자재코드Q777 단가확인".encode(), {})])
    _seed_zip_mail(store, 1, "자료.zip", zbytes)
    embedding = FakeEmbedding()
    _run_index(store, embedding)

    member_hash = store.writer.execute(
        "SELECT member_hash FROM content_archive_member WHERE mail_id=1 AND status='ok'"
    ).fetchone()[0]
    chunk_row = store.writer.execute(
        "SELECT id FROM index_chunk WHERE owner_kind='attachment' AND owner_key=?", (member_hash,)
    ).fetchone()
    assert chunk_row is not None
    header = chunk_text(store.writer, int(chunk_row[0]), count_tokens=embedding.count_tokens)
    assert "첨부: 자료.zip / 견적서.txt" in header
    assert "특수자재코드Q777" in header

    svc = SearchService(embedding)
    res = svc.search(store.writer, "특수자재코드Q777", rewrite=False, rerank=False)
    assert [item["mail_id"] for item in res["items"]] == [1]


def test_member_name_in_filename_index(store: Store) -> None:
    inner = make_zip([("deep.txt", b"deep", {})])
    entries = [
        ("서류/비밀원가표.xlsx", b"enc", {"encrypted": True}),
        ("하위/안압축.zip", inner, {}),
    ] + [(f"폴더/doc{i}.txt", f"body-{i}".encode(), {}) for i in range(6)]
    zbytes = make_zip(entries)
    _seed_zip_mail(store, 1, "묶음.zip", zbytes)
    embedding = FakeEmbedding()
    _run_index(store, embedding)

    names = {r[0] for r in store.writer.execute("SELECT name FROM filename_index")}
    # 상태 무관(ok, encrypted, nested, not_selected)으로 경로 마지막 부분이 모두 이름 색인에 들어간다.
    assert {"묶음.zip", "비밀원가표.xlsx", "안압축.zip", "doc0.txt", "doc5.txt"} <= names

    svc = SearchService(embedding)
    res = svc.search(store.writer, "비밀원가표", rewrite=False, rerank=False)
    assert [item["mail_id"] for item in res["items"]] == [1]


def test_members_follow_owner_mail_state(store: Store) -> None:
    zbytes = make_zip([("부록/명세서.txt", "독점키워드Z999".encode(), {})])
    _seed_zip_mail(store, 1, "첨부묶음.zip", zbytes)
    embedding = FakeEmbedding()
    _run_index(store, embedding)

    member_hash = store.writer.execute(
        "SELECT member_hash FROM content_archive_member WHERE mail_id=1 AND status='ok'"
    ).fetchone()[0]
    assert (
        store.writer.execute(
            "SELECT COUNT(*) FROM index_chunk WHERE owner_kind='attachment' AND owner_key=?", (member_hash,)
        ).fetchone()[0]
        > 0
    )
    assert (
        store.writer.execute("SELECT COUNT(*) FROM filename_index WHERE name='명세서.txt'").fetchone()[0] == 1
    )

    # 소유 메일을 제외하면 안 파일 조각과 이름 색인 행이 다음 색인에서 사라진다.
    with store.batch() as conn:
        set_override(conn, 1, "excluded")
    _run_index(store, embedding)

    assert (
        store.writer.execute(
            "SELECT COUNT(*) FROM index_chunk WHERE owner_kind='attachment' AND owner_key=?", (member_hash,)
        ).fetchone()[0]
        == 0
    )
    assert (
        store.writer.execute(
            "SELECT COUNT(*) FROM index_source WHERE owner_kind='attachment' AND owner_key=?", (member_hash,)
        ).fetchone()[0]
        == 0
    )
    assert (
        store.writer.execute("SELECT COUNT(*) FROM filename_index WHERE name='명세서.txt'").fetchone()[0] == 0
    )
