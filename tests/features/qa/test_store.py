from collections.abc import Callable, Iterator
from contextlib import closing
from pathlib import Path

import pytest

from mailmgr.app.assembly import open_chat_store, open_eval_store, open_store
from mailmgr.core.store import Store
from mailmgr.features.qa import store as qa
from mailmgr.features.qa.domain.answer import Answer, compose, parse_draft
from mailmgr.features.qa.domain.ledger import Ledger
from mailmgr.features.qa.ports import TokenUsage


@pytest.fixture
def mail_db(tmp_path: Path) -> Iterator[Store]:
    with closing(open_store(tmp_path / "data", tmp_path / "config")) as store:
        for mid in (10, 20, 30):
            store.writer.execute(
                "INSERT INTO mail(id,subject,created_at) VALUES(?,?,?)", (mid, "fixture", "2026-11-14")
            )
        yield store


@pytest.fixture
def db(mail_db: Store) -> Iterator[Store]:
    with closing(open_chat_store(mail_db.data_dir, mail_db.config.config_dir)) as chat:
        yield chat


@pytest.fixture
def mail_exists(mail_db: Store) -> Callable[[int], bool]:
    return lambda mid: mail_db.writer.execute("SELECT 1 FROM mail WHERE id=?", (mid,)).fetchone() is not None


def answer(*, removed: bool = False) -> Answer:
    ledger = Ledger()
    ledger.add_passage(10, "납품은 다음 주 월요일입니다.", "납품은 다음 주 월요일입니다.")
    ledger.add_meta(20, {})
    ledger.add_query("list_mails", {"sender": "홍길동"}, 1, mail_ids=(30,))
    draft = parse_draft("납품 [1]\n\n담당 [2]\n\n목록 [3]", known=ledger.numbers)
    return compose(draft, ledger, keep=(0, 2) if removed else None)


def test_create_finish_roundtrip(db: Store, mail_exists: Callable[[int], bool]) -> None:
    conn = db.writer
    with db.batch():
        cid, tid = qa.create_turn(conn, "납품 일자는?")
        assert qa.finish_turn(
            conn, tid, answer(), mail_exists=mail_exists, process={"steps": []}, main_calls=2, llm_calls=4
        )
    turn = qa.get_turn(conn, tid)
    assert turn is not None and turn["status"] == "done"
    assert turn["answer_md"] == answer().answer_md
    assert turn["main_calls"] == 2 and turn["llm_calls"] == 4
    assert turn["citations"][0]["excerpts"][0]["text"] == "납품은 다음 주 월요일입니다."
    assert turn["citations"][2]["mail_ids"] == [30]
    assert qa.get_conversation(conn, cid)["turns"][0] == turn
    assert qa.list_conversations(conn)[0]["running"] is False


def test_last_done_turn_skips_failed_and_stopped(db: Store, mail_exists: Callable[[int], bool]) -> None:
    from mailmgr.features.qa.domain.answer import compose_unsourced

    conn = db.writer
    cid, first = qa.create_turn(conn, "/reply")
    qa.finish_turn(conn, first, compose_unsourced("Q1"), mail_exists=mail_exists, process={"mode": "reply"})
    _, failed = qa.create_turn(conn, "네", conversation_id=cid)
    qa.fail_turn(conn, failed, "timeout")
    _, stopped = qa.create_turn(conn, "다시", conversation_id=cid)
    qa.stop_turn(conn, stopped)
    turn = qa.last_done_turn(conn, cid, before_seq=4)
    assert turn is not None and turn["id"] == first
    assert turn["answer_md"] == "Q1" and turn["process"]["mode"] == "reply"
    assert qa.last_done_turn(conn, cid, before_seq=1) is None


@pytest.mark.parametrize("action", ["stop", "fail"])
def test_finish_only_when_running(db: Store, action: str) -> None:
    cid, tid = qa.create_turn(db.writer, "질문")
    if action == "stop":
        assert qa.stop_turn(db.writer, tid)
    else:
        assert qa.fail_turn(db.writer, tid, "timeout")
    assert not qa.finish_turn(db.writer, tid, answer(), mail_exists=mail_exists)
    assert qa.get_turn(db.writer, tid)["answer_md"] is None
    assert qa.get_conversation(db.writer, cid)["turns"]


def test_delete_conversation_cascades(db: Store, mail_exists: Callable[[int], bool]) -> None:
    cid, tid = qa.create_turn(db.writer, "질문")
    qa.finish_turn(db.writer, tid, answer(), mail_exists=mail_exists)
    assert qa.delete_conversation(db.writer, cid) == [tid]
    for table in ("qa_turn", "qa_citation", "qa_citation_excerpt", "qa_citation_mail", "qa_turn_mail"):
        assert db.writer.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0  # noqa: S608


def test_fail_interrupted_marks_running_turns(db: Store) -> None:
    _, tid = qa.create_turn(db.writer, "질문")
    assert qa.fail_interrupted(db.writer) == 1
    assert qa.get_turn(db.writer, tid)["error"] == "interrupted"
    assert qa.fail_interrupted(db.writer) == 0


def test_title_is_first_question_prefix(db: Store) -> None:
    cid, tid = qa.create_turn(db.writer, "가" * 100)
    assert qa.get_conversation(db.writer, cid)["title"] == "가" * 60
    qa.stop_turn(db.writer, tid)
    qa.create_turn(db.writer, "두 번째", conversation_id=cid)
    assert qa.get_conversation(db.writer, cid)["title"] == "가" * 60


def test_turn_mail_includes_removed_unit_mails(db: Store, mail_exists: Callable[[int], bool]) -> None:
    _, tid = qa.create_turn(db.writer, "질문")
    qa.finish_turn(db.writer, tid, answer(removed=True), mail_exists=mail_exists)
    assert [r[0] for r in db.writer.execute("SELECT mail_id FROM qa_turn_mail ORDER BY mail_id")] == [
        10,
        20,
        30,
    ]


def test_error_stores_code_only(db: Store) -> None:
    _, tid = qa.create_turn(db.writer, "질문")
    with pytest.raises(ValueError, match="invalid_error_code"):
        qa.fail_turn(db.writer, tid, "민감한 메일 내용을 포함한 예외")
    assert qa.get_turn(db.writer, tid)["error"] is None
    assert qa.fail_turn(db.writer, tid, "context_full")
    assert qa.get_turn(db.writer, tid)["error"] == "context_full"
    assert tuple(db.writer.execute("SELECT context_tokens,context_limit FROM qa_turn").fetchone()) == (
        None,
        None,
    )


def test_missing_source_fails_without_saving_answer(
    db: Store, mail_db: Store, mail_exists: Callable[[int], bool]
) -> None:
    _, tid = qa.create_turn(db.writer, "질문")
    mail_db.writer.execute("DELETE FROM mail WHERE id=20")
    assert not qa.finish_turn(db.writer, tid, answer(), mail_exists=mail_exists)
    turn = qa.get_turn(db.writer, tid)
    assert turn["status"] == "failed" and turn["error"] == "source_gone"
    assert turn["answer_md"] is None and turn["citations"] == []


def test_retry_only_last_failed_or_stopped_turn_and_clears_old_result(
    db: Store, mail_exists: Callable[[int], bool]
) -> None:
    cid, tid = qa.create_turn(db.writer, "질문")
    assert not qa.retry_turn(db.writer, tid)
    qa.stop_turn(db.writer, tid)
    assert qa.retry_turn(db.writer, tid)
    assert qa.get_turn(db.writer, tid)["seq"] == 1
    assert qa.finish_turn(db.writer, tid, answer(), mail_exists=mail_exists)
    assert not qa.retry_turn(db.writer, tid)
    _, latest = qa.create_turn(db.writer, "이어 묻기", conversation_id=cid)
    qa.fail_turn(db.writer, latest, "timeout")
    assert not qa.retry_turn(db.writer, tid)
    assert qa.retry_turn(db.writer, latest)
    assert qa.get_turn(db.writer, latest)["error"] is None
    assert [t["id"] for t in qa.previous_turns(db.writer, cid, before_seq=2)] == [tid]


def test_tokens_saved_on_every_ending_and_cleared_on_retry(
    db: Store, mail_exists: Callable[[int], bool]
) -> None:
    zero = {"input": 0, "cached_input": 0, "output": 0}
    _, tid = qa.create_turn(db.writer, "질문")
    assert qa.get_turn(db.writer, tid)["tokens"] == zero
    assert qa.stop_turn(db.writer, tid, tokens=TokenUsage(10, 4, 2))
    assert qa.get_turn(db.writer, tid)["tokens"] == {"input": 10, "cached_input": 4, "output": 2}
    # 중지 뒤에 끝난 호출까지 실행 스레드가 맞춘다. 실행 중인 턴은 고치지 않는다.
    assert qa.save_tokens(db.writer, tid, TokenUsage(12, 4, 3))
    assert qa.get_turn(db.writer, tid)["tokens"] == {"input": 12, "cached_input": 4, "output": 3}
    assert qa.retry_turn(db.writer, tid)
    assert qa.get_turn(db.writer, tid)["tokens"] == zero
    assert not qa.save_tokens(db.writer, tid, TokenUsage(1, 1, 1))
    assert qa.fail_turn(db.writer, tid, "timeout", tokens=TokenUsage(5, 0, 1))
    assert qa.get_turn(db.writer, tid)["tokens"] == {"input": 5, "cached_input": 0, "output": 1}
    assert qa.retry_turn(db.writer, tid)
    assert qa.finish_turn(db.writer, tid, answer(), mail_exists=mail_exists, tokens=TokenUsage(20, 8, 6))
    assert qa.get_turn(db.writer, tid)["tokens"] == {"input": 20, "cached_input": 8, "output": 6}


def test_compaction_roundtrip_and_newest_conversation_first(
    db: Store, mail_exists: Callable[[int], bool]
) -> None:
    from mailmgr.features.qa.compact import Compaction

    cid, tid = qa.create_turn(db.writer, "첫 질문")
    qa.finish_turn(db.writer, tid, answer(), mail_exists=mail_exists)
    summary = "메일 10의 일정 " * 200
    qa.record_compaction(db.writer, cid, tid, Compaction("auto", "", summary, 5000, 1200))
    (item,) = qa.get_conversation(db.writer, cid)["compactions"]
    assert (item["summary"], item["before"], item["after"]) == (summary, 5000, 1200)
    cid2, _ = qa.create_turn(db.writer, "둘째 질문")
    assert [c["id"] for c in qa.list_conversations(db.writer)] == [cid2, cid]


def test_eval_results_are_numbers_only_and_survive_conversation_deletion(db: Store) -> None:
    with closing(open_eval_store(db.data_dir, db.config.config_dir)) as evaluation:
        eid = qa.save_eval(
            evaluation.writer,
            {
                "questions": 2,
                "citation_accuracy": 0.5,
                "unknown_rate": 0.0,
                "by_type": {"search": {"correct": 1}},
                "details": [{"id": 1, "ok": True}],
            },
        )
        cid, tid = qa.create_turn(db.writer, "평가와 별개인 대화")
        assert qa.delete_conversation(db.writer, cid) == [tid]
        result = qa.get_eval(evaluation.writer, eid)
        assert result["questions"] == 2 and result["details"] == [{"id": 1, "ok": True}]
        assert qa.get_eval(evaluation.writer)["id"] == eid
        with pytest.raises(ValueError, match="invalid_eval"):
            qa.save_eval(evaluation.writer, {"questions": 1, "details": [{"question": "민감한 원문"}]})


def test_context_saved_read_and_cleared_on_retry(db: Store) -> None:
    from mailmgr.features.qa import ports

    _, tid = qa.create_turn(db.writer, "질문")
    assert qa.get_turn(db.writer, tid)["context"] is None
    assert qa.save_context(db.writer, tid, ports.MainContext(900, 8192, 2100))
    assert qa.stop_turn(db.writer, tid)
    assert qa.get_turn(db.writer, tid)["context"] == {"tokens": 900, "limit": 8192}
    assert qa.retry_turn(db.writer, tid)
    assert qa.get_turn(db.writer, tid)["context"] is None
