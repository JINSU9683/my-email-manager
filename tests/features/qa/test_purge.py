import pytest

from mailmgr.core.events import MAIL_PURGED, publish
from mailmgr.core.store import Store
from mailmgr.features.qa import store as qa
from mailmgr.features.qa.domain.answer import compose, parse_draft
from mailmgr.features.qa.domain.ledger import Ledger
from mailmgr.features.qa.schema import QA_MIGRATIONS

from ..ingestion.synth import html_reply, mail, put
from ..ingestion.test_synthetic import KIM, LEE, PARK, _norm
from ..ingestion.test_synthetic import env as env
from .test_store import answer
from .test_store import db as db


def test_restored_replaced_repoints_citations_and_keeps_conversation(db: Store) -> None:
    cid, tid = qa.create_turn(db.writer, "질문")
    qa.finish_turn(db.writer, tid, answer())
    with db.batch() as conn:
        publish(conn, MAIL_PURGED, {"mail_id": 10, "reason": "restored_replaced", "by": 20})
    assert qa.get_conversation(db.writer, cid) is not None
    assert qa.get_turn(db.writer, tid)["citations"][0]["mail_id"] == 20
    assert [r[0] for r in db.writer.execute("SELECT mail_id FROM qa_turn_mail ORDER BY mail_id")] == [20, 30]
    publish(db.writer, MAIL_PURGED, {"mail_id": 30, "reason": "restored_replaced", "by": 20})
    assert qa.get_turn(db.writer, tid)["citations"][2]["mail_ids"] == [20]


@pytest.mark.parametrize("reason", ["user", "restored_orphaned", "restored_replaced"])
def test_other_reason_deletes_whole_conversation(db: Store, reason: str) -> None:
    cid, tid = qa.create_turn(db.writer, "질문")
    qa.finish_turn(db.writer, tid, answer(removed=True))
    qa.create_turn(db.writer, "이어 묻기", conversation_id=cid)
    publish(db.writer, MAIL_PURGED, {"mail_id": 20, "reason": reason})
    assert qa.get_conversation(db.writer, cid) is None
    assert db.writer.execute("SELECT COUNT(*) FROM qa_turn").fetchone()[0] == 0


def test_purge_of_uncited_mail_changes_nothing(db: Store) -> None:
    cid, tid = qa.create_turn(db.writer, "질문")
    qa.finish_turn(db.writer, tid, answer())
    publish(db.writer, MAIL_PURGED, {"mail_id": 99, "reason": "user"})
    assert qa.get_conversation(db.writer, cid) is not None


def test_deleting_cited_restored_mail_row_does_not_fail(db: Store) -> None:
    cid, tid = qa.create_turn(db.writer, "질문")
    qa.finish_turn(db.writer, tid, answer())
    with db.batch() as conn:
        conn.execute("DELETE FROM mail WHERE id=10")
        publish(conn, MAIL_PURGED, {"mail_id": 10, "reason": "restored_replaced", "by": 20})
    assert qa.get_turn(db.writer, tid)["citations"][0]["mail_id"] == 20
    assert qa.get_conversation(db.writer, cid) is not None


def test_no_foreign_key_to_mail(db: Store) -> None:
    for table in ("qa_citation", "qa_citation_excerpt", "qa_citation_mail", "qa_turn_mail"):
        refs = db.writer.execute(f"PRAGMA foreign_key_list({table})").fetchall()
        assert all(r["table"] not in {"mail", "attachment"} for r in refs)


def test_purge_trigger_rolled_back_with_event(db: Store) -> None:
    cid, tid = qa.create_turn(db.writer, "질문")
    qa.finish_turn(db.writer, tid, answer())
    with pytest.raises(RuntimeError), db.batch() as conn:
        publish(conn, MAIL_PURGED, {"mail_id": 10, "reason": "user"})
        assert qa.get_conversation(conn, cid) is None
        raise RuntimeError("rollback")
    assert qa.get_conversation(db.writer, cid) is not None


def test_normalizer_replaces_a_cited_restored_mail(env: tuple) -> None:
    store, cap, scan, folder = env
    store.migrate(QA_MIGRATIONS)
    quoted = ("이수연", "lee@example.test", "2026년 3월 2일 월요일 오전 8:00", "원 공지\n공지 내용입니다.")
    reply = put(
        cap,
        scan,
        folder,
        mail(
            "r1",
            subject="RE: 원 공지",
            sender=PARK,
            to=[LEE],
            minutes=60,
            html=html_reply("첫 회신", [quoted]),
        ),
    )
    _norm(store, reply)
    restored = store.writer.execute("SELECT id FROM mail WHERE is_restored=1").fetchone()[0]
    ledger = Ledger()
    ledger.add_meta(restored, {"subject": "원 공지"})
    cid, tid = qa.create_turn(store.writer, "원 공지는?")
    qa.finish_turn(store.writer, tid, compose(parse_draft("원 공지 [1]", known={1}), ledger))
    original = put(
        cap,
        scan,
        folder,
        mail(
            "r0", subject="원 공지", sender=LEE, to=[PARK, KIM], minutes=-60, html="<p>공지 내용입니다.</p>"
        ),
    )
    _norm(store, original)
    assert store.writer.execute("SELECT 1 FROM mail WHERE id=?", (restored,)).fetchone() is None
    assert qa.get_conversation(store.writer, cid) is not None
    assert qa.get_turn(store.writer, tid)["citations"][0]["mail_id"] == original
    assert not store.writer.execute("PRAGMA foreign_key_check").fetchall()
