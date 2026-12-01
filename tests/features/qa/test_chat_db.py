import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from mailmgr.app import assembly
from mailmgr.core.events import MAIL_PURGED, publish
from mailmgr.core.store import Store
from mailmgr.features.qa import store as qa

from .legacy_schema import LEGACY_SEARCH_EVAL_MIGRATIONS, QA_MIGRATIONS

CHAT_TABLES = (
    "qa_conversation",
    "qa_turn",
    "qa_citation",
    "qa_citation_excerpt",
    "qa_citation_mail",
    "qa_turn_mail",
)
EVAL_TABLES = ("qa_eval_run", "search_eval_run", "search_eval_question")


def _conversation(conn: sqlite3.Connection, mid: int) -> tuple[int, int]:
    cid, tid = qa.create_turn(conn, f"질문 {mid}")
    cur = conn.execute(
        "INSERT INTO qa_citation(turn_id,number,kind,mail_id) VALUES (?,1,'mail',?)", (tid, mid)
    )
    conn.execute(
        "INSERT INTO qa_citation_excerpt VALUES (?,0,'근거','대체','mail','mail_body',NULL,NULL)",
        (cur.lastrowid,),
    )
    conn.execute("INSERT INTO qa_citation_mail VALUES (?,0,?)", (cur.lastrowid, mid))
    conn.execute("INSERT INTO qa_turn_mail VALUES (?,?)", (tid, mid))
    return cid, tid


def _legacy(tmp_path: Path) -> Store:
    mail = Store(tmp_path / "data")
    mail.migrate([*assembly.MIGRATIONS, *QA_MIGRATIONS, *LEGACY_SEARCH_EVAL_MIGRATIONS])
    with mail.batch() as conn:
        _conversation(conn, 10)
        _conversation(conn, 20)
        qa.save_eval(conn, {"questions": 3})
        conn.execute(
            "INSERT INTO search_eval_run(started_at,settings,recall_at_10,mrr,by_type,timings)"
            " VALUES ('now','{}',1,1,'{}','{}')"
        )
        conn.execute("INSERT INTO search_eval_question VALUES ('Q1','질문','[10]','fact','sample',1)")
    return mail


def _counts(store: Store, tables: tuple[str, ...]) -> list[int]:
    return [
        store.writer.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]  # noqa: S608
        for table in tables
    ]


def test_move_copies_rows_once_and_drops_mail_tables_and_triggers(tmp_path: Path) -> None:
    with (
        closing(_legacy(tmp_path)) as mail,
        closing(assembly.open_chat_store(mail.data_dir, tmp_path / "config")) as chat,
        closing(assembly.open_eval_store(mail.data_dir, tmp_path / "config")) as evaluation,
    ):
        assert qa.move_from_mail_db(chat, evaluation, mail)
        assert _counts(chat, CHAT_TABLES) == [2] * 6
        assert _counts(evaluation, EVAL_TABLES) == [1] * 3
        assert not mail.writer.execute(
            "SELECT name FROM sqlite_schema WHERE name GLOB 'qa_*' OR name GLOB 'search_eval_*'"
        ).fetchall()
        assert not qa.move_from_mail_db(chat, evaluation, mail)
        assert _counts(chat, CHAT_TABLES) == [2] * 6
        assert _counts(evaluation, EVAL_TABLES) == [1] * 3


def test_move_interrupted_then_retried_is_complete(tmp_path: Path) -> None:
    with closing(_legacy(tmp_path)) as mail:
        with (
            closing(assembly.open_chat_store(mail.data_dir, tmp_path / "config")) as chat,
            closing(assembly.open_eval_store(mail.data_dir, tmp_path / "config")) as evaluation,
        ):
            evaluation.writer.execute(
                "CREATE TRIGGER fail_copy BEFORE INSERT ON search_eval_run"
                " BEGIN SELECT RAISE(ABORT, 'interrupted copy'); END"
            )
            with pytest.raises(sqlite3.IntegrityError, match="interrupted copy"):
                qa.move_from_mail_db(chat, evaluation, mail)
            assert _counts(mail, CHAT_TABLES) == [2] * 6
            assert _counts(mail, EVAL_TABLES) == [1] * 3
            assert _counts(evaluation, EVAL_TABLES) == [0] * 3
            assert _counts(chat, CHAT_TABLES) == [2] * 6
            evaluation.writer.execute("DROP TRIGGER fail_copy")
            mail.writer.execute("UPDATE qa_conversation SET title='다시 옮길 원본' WHERE id=1")
        with (
            closing(assembly.open_chat_store(mail.data_dir, tmp_path / "config")) as chat,
            closing(assembly.open_eval_store(mail.data_dir, tmp_path / "config")) as evaluation,
        ):
            assert qa.move_from_mail_db(chat, evaluation, mail)
            assert _counts(chat, CHAT_TABLES) == [2] * 6
            assert _counts(evaluation, EVAL_TABLES) == [1] * 3
            assert qa.get_conversation(chat.writer, 1)["title"] == "다시 옮길 원본"


def test_purge_event_deletes_conversation_after_restart(tmp_path: Path) -> None:
    data, config = tmp_path / "data", tmp_path / "config"
    assembly.open_store(data, config).close()
    with closing(Store(data)) as mail, closing(assembly.open_chat_store(data, config)) as chat:
        removed, _ = _conversation(chat.writer, 10)
        kept, _ = _conversation(chat.writer, 20)
        with mail.batch() as conn:
            publish(conn, MAIL_PURGED, {"mail_id": 10, "reason": "user"})
    with closing(Store(data)) as mail, closing(assembly.open_chat_store(data, config)) as chat:
        assert qa.sync_purges(chat.writer, mail.writer) == 1
        assert qa.get_conversation(chat.writer, removed) is None
        assert qa.get_conversation(chat.writer, kept) is not None
        assert qa.sync_purges(chat.writer, mail.writer) == 0


def test_restored_replaced_relinks_instead_of_deleting(tmp_path: Path) -> None:
    data, config = tmp_path / "data", tmp_path / "config"
    assembly.open_store(data, config).close()
    with closing(Store(data)) as mail, closing(assembly.open_chat_store(data, config)) as chat:
        cid, tid = _conversation(chat.writer, 10)
        chat.writer.execute("INSERT INTO qa_turn_mail VALUES (?,20)", (tid,))
        with mail.batch() as conn:
            publish(conn, MAIL_PURGED, {"mail_id": 10, "reason": "restored_replaced", "by": 20})
        assert qa.sync_purges(chat.writer, mail.writer) == 1
        turn = qa.get_conversation(chat.writer, cid)["turns"][0]
        assert turn["citations"][0]["mail_id"] == 20
        assert turn["citations"][0]["mail_ids"] == [20]
        assert [r[0] for r in chat.writer.execute("SELECT mail_id FROM qa_turn_mail")] == [20]
