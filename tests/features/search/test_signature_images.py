from pathlib import Path
from unittest.mock import Mock

from mailmgr.app.assembly import MIGRATIONS
from mailmgr.app.qa_read import QaReader
from mailmgr.core.llm import LlmGateway
from mailmgr.core.store import Store
from mailmgr.features.interpretation.recent import pending_mails
from mailmgr.features.interpretation.service import FilesJob, eligible_hashes, mail_files, mail_input
from mailmgr.features.search.service import _files
from mailmgr.features.triage.service import current_state

from .conftest import BODY, FakeEmbedding, add_mail, indexer, run_index


def test_upgrade_removes_only_signature_uses_from_readers_queues_and_index(tmp_path: Path) -> None:
    private, shared, mixed, unknown = (char * 64 for char in "abcd")
    old_migrations = [m for m in MIGRATIONS if (m.namespace, m.version) != ("ingestion", 11)]
    store = Store(tmp_path)
    try:
        store.migrate(old_migrations)
        conn = store.writer
        for digest in (private, shared, mixed, unknown):
            conn.execute("INSERT INTO image VALUES (?,'ok',600,600,0)", (digest,))
        for mid, hashes in (
            (1, [private, shared]),
            (2, [shared]),
            (3, [mixed, mixed, unknown]),
            (4, [private]),
        ):
            add_mail(conn, mid)
            conn.executemany(
                "INSERT INTO body_image VALUES (?, ?, ?, 'cid')",
                [(mid, seq, digest) for seq, digest in enumerate(hashes)],
            )
        marker = "![그림](img:{})".format
        sig = f"--\n{marker(private)}\n{marker(shared)}"
        conn.execute(
            "UPDATE mail_body SET new_body_md=?,signature_md=? WHERE mail_id=1", (f"{BODY}\n\n{sig}", sig)
        )
        conn.execute("UPDATE mail_body SET new_body_md=? WHERE mail_id=2", (f"{BODY}\n{marker(shared)}",))
        sig = f"--\n{marker(mixed)}"
        conn.execute(
            "UPDATE mail_body SET new_body_md=?,signature_md=? WHERE mail_id=3",
            (f"{BODY}\n{marker(mixed)}\n\n{sig}", sig),
        )
        conn.execute(
            "INSERT INTO body_block(mail_id,seq,kind,text_md) VALUES (4,1,'quote',?)",
            (f"{BODY}\n\n--\n{marker(private)}",),
        )
        # CID가 있는 서명 첨부의 is_inline 값이 틀려도 일반 첨부로 다시 들어오지 않는다.
        conn.execute(
            "INSERT INTO attachment(mail_id,ordinal,filename,content_id,blob_hash,method)"
            " VALUES (1,1,'signature.png','logo',?,'file')",
            (private,),
        )
        for digest in (private, shared):
            conn.execute(
                "INSERT INTO image_text(blob_hash,status,description,created_at)"
                " VALUES (?,'done','설명','now')",
                (digest,),
            )
            conn.execute(
                "INSERT INTO index_source"
                " (owner_kind,owner_key,input_hash,triage_state,embed_model,indexed_at)"
                " VALUES ('image',?,'previous','indexed','fake-hash-v1','now')",
                (digest,),
            )
        conn.execute(
            "INSERT INTO mail_interpretation(mail_id,status,summary,summary_method,input_hash)"
            " VALUES (1,'done','예전 요약','body','previous')"
        )

        store.migrate(MIGRATIONS)
        assert [
            tuple(row) for row in conn.execute("SELECT * FROM signature_image ORDER BY mail_id,blob_hash")
        ] == [
            (1, private),
            (1, shared),
            (4, private),
        ]
        assert conn.execute("SELECT count(*) FROM body_image").fetchone()[0] == 7
        reader = QaReader(conn, tmp_path)
        for mid in (1, 4):
            assert not mail_files(conn, mid, "")
            assert not _files(conn, mid)
            assert not reader.content_images(mid)
            assert reader.file_text(mid, private) is None
        assert [ref.blob_hash for ref in mail_files(conn, 2, "")] == [shared]
        assert [ref[1] for ref in _files(conn, 2)] == [shared]
        assert eligible_hashes(conn, current_state) == {shared, mixed, unknown}
        job = FilesJob(store.blobs, current_state, Mock(spec=LlmGateway))
        assert set(job.pending(conn, 20)) == {("image_summary", shared), ("image", mixed), ("image", unknown)}
        assert job.pending(conn, 20, [1, 4]) == []
        assert 1 in pending_mails(conn, current_state)
        value = mail_input(conn, 1, "indexed")
        assert value is not None and not value.files
        run_index(indexer(store, FakeEmbedding())[0])
        assert [
            row[0] for row in conn.execute("SELECT owner_key FROM index_source WHERE owner_kind='image'")
        ] == [shared]
        assert conn.execute("SELECT 1 FROM image_text WHERE blob_hash=?", (private,)).fetchone()
    finally:
        store.close()
