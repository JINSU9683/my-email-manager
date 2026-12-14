import sqlite3
from pathlib import Path

import pytest

from mailmgr.app.assembly import MIGRATIONS, open_store
from mailmgr.core.store import Store
from mailmgr.features.interpretation.okf import InterpretationWriter


def test_migration_keeps_existing_rows_and_defaults_method_llm(tmp_path: Path) -> None:
    store = Store(tmp_path)
    try:
        store.migrate([m for m in MIGRATIONS if m.namespace != "interpretation" or m.version <= 4])
        with store.batch() as c:
            c.execute("INSERT INTO mail(id,created_at) VALUES (1,'2026-01-01')")
            c.execute(
                "INSERT INTO file_relation(mail_id,blob_hash,kind,seq,relation,status)"
                " VALUES (1,?,'attachment',1,'정기 점검에 필요한 세부 수치','done')",
                ("b" * 64,),
            )
        assert store.migrate(
            [m for m in MIGRATIONS if m.namespace != "interpretation" or m.version <= 5]
        ) == [("interpretation", 5)]
        assert tuple(
            c.execute(
                "SELECT mail_id,blob_hash,kind,seq,relation,status,method FROM file_relation"
            ).fetchone()
        ) == (1, "b" * 64, "attachment", 1, "정기 점검에 필요한 세부 수치", "done", "llm")
    finally:
        store.close()


def test_open_store_adds_detail_to_existing_card_table(tmp_path: Path) -> None:
    store = Store(tmp_path)
    store.migrate([m for m in MIGRATIONS if m.namespace != "interpretation" or m.version <= 5])
    conn = store.writer
    conn.execute("INSERT INTO thread(id) VALUES (1)")
    conn.execute(
        "INSERT INTO thread_card(thread_id,status,method,summary,input_hash,created_at)"
        " VALUES (1,'done','llm','기존 요약','판 1 지문','2026-01-01')"
    )
    conn.execute("INSERT INTO thread_card_mail VALUES (1,10,'기존 한 줄','report','hash')")
    rootpage = conn.execute("SELECT rootpage FROM sqlite_schema WHERE name='thread_card'").fetchone()[0]
    store.close()

    store = open_store(tmp_path)
    try:
        conn = store.writer
        assert conn.execute("SELECT rootpage FROM sqlite_schema WHERE name='thread_card'").fetchone()[0] == (
            rootpage
        )
        assert tuple(
            conn.execute("SELECT summary,detail,detail_hash,input_hash,format FROM thread_card").fetchone()
        ) == (
            "기존 요약",
            "",
            "",
            "판 1 지문",
            1,
        )
        assert conn.execute("SELECT line FROM thread_card_mail").fetchone()[0] == "기존 한 줄"
        conn.execute("UPDATE thread_card SET detail=?", ("가" * 600,))
        for invalid in ("가" * 601, None):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute("UPDATE thread_card SET detail=?", (invalid,))
        assert not store.migrate(MIGRATIONS)
    finally:
        store.close()


def test_thread_event_has_no_mail_id_and_does_not_reindex_mails(tmp_path: Path) -> None:
    from mailmgr.core import events

    store = Store(tmp_path)
    store.migrate(MIGRATIONS)
    try:
        assert getattr(events, "THREAD_INTERPRETED", None) == "thread.interpreted"
        with store.batch() as c:
            events.publish(c, events.THREAD_INTERPRETED, {"thread_id": 7})
        assert store.writer.execute("SELECT COUNT(*) FROM event_mail_revision").fetchone()[0] == 0
    finally:
        store.close()


def test_purged_member_deletes_card_in_same_transaction(tmp_path: Path) -> None:
    from mailmgr.core.events import MAIL_PURGED, publish

    store = Store(tmp_path)
    store.migrate(MIGRATIONS)
    c = store.writer
    try:
        c.execute("INSERT INTO thread(id,title) VALUES (1,'합성 스레드')")
        c.execute(
            "INSERT INTO thread_card(thread_id,status,method,input_hash,created_at)"
            " VALUES (1,'done','rule','input','2026-01-01')"
        )
        c.execute(
            "INSERT INTO thread_card_mail(thread_id,mail_id,line,role,body_hash)"
            " VALUES (1,99,'한 줄','other','hash')"
        )
        c.execute("BEGIN")
        publish(c, MAIL_PURGED, {"mail_id": 99})
        assert c.execute("SELECT COUNT(*) FROM thread_card").fetchone()[0] == 0
        assert c.execute("SELECT COUNT(*) FROM thread_card_mail").fetchone()[0] == 0
        c.rollback()
        assert c.execute("SELECT COUNT(*) FROM thread_card").fetchone()[0] == 1
        c.execute("DELETE FROM thread WHERE id=1")
        assert c.execute("SELECT COUNT(*) FROM thread_card").fetchone()[0] == 0
    finally:
        store.close()


def test_restored_mail_replaced_by_real_mail_deletes_card(tmp_path: Path) -> None:
    from mailmgr.core.events import MAIL_PURGED, publish

    store = Store(tmp_path)
    store.migrate(MIGRATIONS)
    try:
        with store.batch() as c:
            c.execute("INSERT INTO thread(id) VALUES (1)")
            c.execute(
                "INSERT INTO thread_card(thread_id,status,method,input_hash,created_at)"
                " VALUES (1,'done','rule','input','2026-01-01')"
            )
            c.execute(
                "INSERT INTO thread_card_mail(thread_id,mail_id,line,role,body_hash)"
                " VALUES (1,99,'복원 메일 줄','other','hash')"
            )
            publish(c, MAIL_PURGED, {"mail_id": 99, "reason": "restored_replaced", "replacement_id": 100})
            assert not c.execute("SELECT 1 FROM thread_card").fetchone()
    finally:
        store.close()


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


def test_purged_parent_deletes_reply_summary_in_same_transaction(tmp_path: Path) -> None:
    from mailmgr.core.events import MAIL_PURGED, publish

    store = Store(tmp_path)
    store.migrate(MIGRATIONS)
    c = store.writer
    try:
        c.execute("INSERT INTO mail(id,created_at) VALUES (2,'2026-01-01'), (3,'2026-01-01')")
        c.execute(
            "INSERT INTO mail_interpretation"
            "(mail_id,status,summary,summary_method,input_hash,context_mail_id)"
            " VALUES (2,'done','회신 요약','llm','h2',99),"
            " (3,'done','단독 요약','llm','h3',NULL)"
        )
        c.execute(
            "INSERT INTO file_relation(mail_id,blob_hash,kind,seq,relation,status)"
            " VALUES (2,?,'attachment',1,'첨부 관계','done')",
            ("f" * 64,),
        )
        c.execute("BEGIN")
        publish(c, MAIL_PURGED, {"mail_id": 99})
        ids_left = [int(r[0]) for r in c.execute("SELECT mail_id FROM mail_interpretation ORDER BY mail_id")]
        relations_for_2 = c.execute("SELECT COUNT(*) FROM file_relation WHERE mail_id=2").fetchone()[0]
        assert ids_left == [3] and relations_for_2 == 0
        c.rollback()
        ids_after_rollback = [
            int(r[0]) for r in c.execute("SELECT mail_id FROM mail_interpretation ORDER BY mail_id")
        ]
        assert ids_after_rollback == [2, 3]
        assert c.execute("SELECT COUNT(*) FROM file_relation WHERE mail_id=2").fetchone()[0] == 1
    finally:
        store.close()


def test_migration_10_raises_summary_limit_to_150_and_preserves_rows_and_trigger(tmp_path: Path) -> None:
    from mailmgr.core.events import MAIL_PURGED, publish

    store = Store(tmp_path)
    try:
        store.migrate([m for m in MIGRATIONS if m.namespace != "interpretation" or m.version <= 9])
        c = store.writer
        c.execute("INSERT INTO mail(id,created_at) VALUES (2,'2026-01-01'), (3,'2026-01-01')")
        c.execute(
            "INSERT INTO mail_interpretation"
            "(mail_id,status,summary,summary_method,input_hash,context_mail_id)"
            " VALUES (2,'done','기존 회신 요약','llm','h2',99)"
        )
        c.execute(
            "INSERT INTO file_relation(mail_id,blob_hash,kind,seq,relation,status)"
            " VALUES (2,?,'attachment',1,'첨부 관계','done')",
            ("e" * 64,),
        )
        with pytest.raises(sqlite3.IntegrityError):
            c.execute(
                "INSERT INTO mail_interpretation"
                "(mail_id,status,summary,summary_method,input_hash)"
                " VALUES (3,'done',?,'llm','h3')",
                ("가" * 120,),
            )

        assert store.migrate(MIGRATIONS) == [("interpretation", 10), ("interpretation", 11)]
        assert c.execute("PRAGMA foreign_key_check").fetchall() == []
        assert tuple(
            c.execute(
                "SELECT mail_id,summary,context_mail_id FROM mail_interpretation WHERE mail_id=2"
            ).fetchone()
        ) == (2, "기존 회신 요약", 99)
        assert c.execute(
            "SELECT 1 FROM sqlite_master WHERE type='index' AND name='mail_interpretation_context'"
        ).fetchone()

        s150 = "가" * 150
        c.execute(
            "INSERT INTO mail_interpretation"
            "(mail_id,status,summary,summary_method,input_hash)"
            " VALUES (3,'done',?,'llm','h3')",
            (s150,),
        )
        assert c.execute("SELECT summary FROM mail_interpretation WHERE mail_id=3").fetchone()[0] == s150
        with pytest.raises(sqlite3.IntegrityError):
            c.execute("UPDATE mail_interpretation SET summary=? WHERE mail_id=3", ("가" * 151,))

        # 완전 삭제 트리거가 마이그레이션 뒤에도 같은 트랜잭션에서 동작한다.
        c.execute("BEGIN")
        publish(c, MAIL_PURGED, {"mail_id": 99})
        assert [int(r[0]) for r in c.execute("SELECT mail_id FROM mail_interpretation ORDER BY mail_id")] == [
            3
        ]
        assert c.execute("SELECT COUNT(*) FROM file_relation WHERE mail_id=2").fetchone()[0] == 0
        c.rollback()

        # ON DELETE CASCADE 외래 키가 유지된다.
        c.execute("DELETE FROM mail WHERE id=3")
        assert [int(r[0]) for r in c.execute("SELECT mail_id FROM mail_interpretation ORDER BY mail_id")] == [
            2
        ]
    finally:
        store.close()
