from pathlib import Path

from mailmgr.app.assembly import MIGRATIONS
from mailmgr.core.store import Store
from mailmgr.features.interpretation.okf import InterpretationWriter


def test_legacy_layers_migrate_without_model_text_in_normalized_tables(tmp_path: Path) -> None:
    store = Store(tmp_path)
    old = [
        m
        for m in MIGRATIONS
        if m.namespace != "interpretation"
        and not (m.namespace in {"attachments", "core.llm"} and m.version > 1)
    ]
    store.migrate(old)
    with store.batch() as c:
        c.execute(
            "INSERT INTO image_text (blob_hash,status,width,height,text_md,description,created_at)"
            " VALUES ('image','done',800,600,'old AI image text','old description','2026-01-01')"
        )
        c.execute(
            "INSERT INTO image_text (blob_hash,status,width,height,created_at)"
            " VALUES ('logo','decorative',240,64,'2026-01-01')"
        )
        c.execute(
            "INSERT INTO attachment_text (blob_hash,status,text_md,extractor,extractor_version,created_at)"
            " VALUES ('text','done','rule text','text',2,'2026-01-01')"
        )
        c.execute(
            "INSERT INTO attachment_text (blob_hash,status,text_md,extractor,extractor_version,model,"
            "created_at)"
            " VALUES ('scan','done','old AI scan text','vlm',2,'old-model','2026-01-01')"
        )
        c.execute(
            "INSERT INTO attachment_summary (blob_hash,status,summary,created_at)"
            " VALUES ('scan','done','old summary','2026-01-01')"
        )
    store.migrate(MIGRATIONS)
    c = store.writer
    assert tuple(
        c.execute("SELECT status,width,height,is_decorative FROM image WHERE blob_hash='image'").fetchone()
    ) == ("ok", 800, 600, 0)
    assert c.execute("SELECT is_decorative FROM image WHERE blob_hash='logo'").fetchone()[0] == 1
    assert tuple(
        c.execute("SELECT status,text_md,extractor FROM attachment_text WHERE blob_hash='scan'").fetchone()
    ) == ("no_text_layer", "", "pypdfium2")
    assert (
        c.execute("SELECT text_md FROM attachment_text WHERE blob_hash='text'").fetchone()[0] == "rule text"
    )
    assert c.execute("SELECT count(*) FROM image_text").fetchone()[0] == 0
    assert c.execute("SELECT count(*) FROM attachment_interpretation").fetchone()[0] == 0
    assert not c.execute("SELECT name FROM sqlite_master WHERE name LIKE 'legacy_%'").fetchall()
    assert not store.migrate(MIGRATIONS)
    store.close()


def test_unsupported_image_is_failed_instead_of_waiting_forever(tmp_path: Path) -> None:
    store = Store(tmp_path)
    store.migrate(MIGRATIONS)
    digest = store.blobs.put(b"unsupported image bytes")
    with store.batch() as c:
        c.execute(
            "INSERT INTO mail (id, subject, created_at) VALUES (1, 'unsupported', '2026-01-01T00:00:00Z')"
        )
        c.execute(
            "INSERT INTO mail_body (mail_id, body_source, new_body_md, normalizer_version)"
            " VALUES (1, 'plain', '', 2)"
        )
        c.execute(
            "INSERT INTO image (blob_hash, status, is_decorative) VALUES (?, 'unsupported', 0)", (digest,)
        )
        c.execute(
            "INSERT INTO body_image (mail_id, seq, blob_hash, origin) VALUES (1, 0, ?, 'cid')", (digest,)
        )
        c.execute(
            "INSERT INTO mail_interpretation (mail_id, status, summary, summary_method, input_hash)"
            " VALUES (1, 'failed', 'failed', 'body', 'input')"
        )
        c.execute(
            "INSERT INTO file_relation (mail_id, blob_hash, kind, seq, relation, status)"
            " VALUES (1, ?, 'image', 0, '', 'failed')",
            (digest,),
        )
        InterpretationWriter(c, tmp_path / "okf", lambda c, m: "indexed").render(1)
    text = (tmp_path / "okf/ai/mails/2026-01/m-000001.md").read_text("utf-8")
    assert "(해석 대기)" not in text and text.count("(해석 실패)") == 2
    store.close()
