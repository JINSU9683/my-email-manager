from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest

from mailmgr.app.config import Settings
from mailmgr.app.search_runtime import SearchRuntime
from mailmgr.core.config import default_config_store
from mailmgr.core.llm import load_stage, save_stage
from mailmgr.core.llm.prompts import prompt_version
from mailmgr.core.store import Store
from mailmgr.features.search.evaluation import import_sample_questions, recent_results, run_evaluation
from mailmgr.features.search.query import SearchService

from .conftest import FakeEmbedding, add_mail, indexer, run_index


def test_evaluation_candidates_use_database_prompt(store: Store) -> None:
    from core.test_llm import Recorder
    from mailmgr.core.llm import LlmGateway, MemoryCredentialStore
    from mailmgr.features.search.evaluation import generate_candidates

    with store.batch() as conn:
        pass  # Defaults no longer need database registration.
        add_mail(conn, 1)
        save_stage(
            default_config_store(),
            replace(
                load_stage(default_config_store(), "eval_question"), system_prompt="custom eval instruction"
            ),
        )
    run_index(indexer(store, FakeEmbedding())[0])
    recorder = Recorder('{"questions":[{"question":"프로젝트 검토 결과는?","mail_id":1,"type":"body"}]}')
    gateway = LlmGateway(MemoryCredentialStore(), store.data_dir / "logs", recorder)
    assert generate_candidates(store.writer, gateway)[0]["answer_mail_ids"] == [1]
    assert recorder.sent[0][0].content == "custom eval instruction"
    assert len(recorder.sent[0]) == 2
    assert store.writer.execute("SELECT prompt_version FROM ai_run").fetchone()[0] == prompt_version(
        "custom eval instruction", None
    )


RELEASE = Path(__file__).resolve().parents[3] / "pst_sample" / "2026-11-08_v1.0.0"


def test_sample_96_qa_message_ids_resolve_idempotently(store: Store, eval_db: Store) -> None:
    if not RELEASE.exists():
        pytest.skip("샘플 배포본 없음")
    ground = json.loads(next(RELEASE.glob("ground_truth_*.json")).read_text("utf-8"))
    ids = {}
    with store.batch() as conn:
        for mid, message in enumerate(ground["messages"], 101):
            ids[message["id"]] = mid
            conn.execute(
                "INSERT INTO mail(id,internet_message_id,created_at) VALUES(?,?,'2026-01-01')",
                (mid, message["internet_message_id"].upper()),
            )
        assert import_sample_questions(eval_db.writer, RELEASE, mail_conn=conn) == 96
        assert import_sample_questions(eval_db.writer, RELEASE, mail_conn=conn) == 96
    assert eval_db.writer.execute("SELECT count(*) FROM search_eval_question").fetchone()[0] == 96
    question = eval_db.writer.execute("SELECT * FROM search_eval_question WHERE id='QA-S01-01'").fetchone()
    assert json.loads(question["answer_mail_ids"]) == [ids["S01-M03"]]


def test_sample_import_skips_followup_conversations(store: Store, eval_db: Store, tmp_path: Path) -> None:
    if not RELEASE.exists():
        pytest.skip("샘플 배포본 없음")
    ground = json.loads(next(RELEASE.glob("ground_truth_*.json")).read_text("utf-8"))
    for mid, message in enumerate(ground["messages"], 101):
        store.writer.execute(
            "INSERT INTO mail(id,internet_message_id,created_at) VALUES(?,?,'2026-01-01')",
            (mid, message["internet_message_id"]),
        )
    followups = tmp_path / "qa_followups_v1.json"
    followups.write_text(
        json.dumps([{"id": "followup-1", "type": "followup", "turns": [{"question": "질문"}]}]),
        encoding="utf-8",
    )
    import shutil

    shutil.copyfile(next(RELEASE.glob("qa_*.json")), tmp_path / "qa_sample.json")
    shutil.copyfile(next(RELEASE.glob("ground_truth_*.json")), tmp_path / "ground_truth_sample.json")
    assert import_sample_questions(eval_db.writer, tmp_path, mail_conn=store.writer) == 96
    assert eval_db.writer.execute("SELECT count(*) FROM search_eval_question").fetchone()[0] == 96


def test_missing_sample_evidence_does_not_partially_import(store: Store, eval_db: Store) -> None:
    if not RELEASE.exists():
        pytest.skip("샘플 배포본 없음")
    with pytest.raises(ValueError, match="근거"):
        import_sample_questions(eval_db.writer, RELEASE, mail_conn=store.writer)
    assert eval_db.writer.execute("SELECT count(*) FROM search_eval_question").fetchone()[0] == 0


def test_evaluation_saves_metrics_and_no_mail_or_question_text(store: Store, eval_db: Store) -> None:
    with store.batch() as conn:
        add_mail(conn, 1, body="비공개예산 측정 결과와 검토 의견을 길게 공유합니다.")
    eval_db.writer.execute("INSERT INTO search_eval_question VALUES('a','비공개예산','[1]','body','user',1)")
    eval_db.writer.execute(
        "INSERT INTO search_eval_question VALUES('disabled','없는질문','[9]','body','user',0)"
    )
    fake = FakeEmbedding()
    run_index(indexer(store, fake)[0])
    result = run_evaluation(store.writer, SearchService(fake), eval_conn=eval_db.writer, mode="keyword")
    assert result["recall_at_10"] == 1 and result["mrr"] == 1
    assert result["timings"]["count"] == 1
    assert recent_results(eval_db.writer)[0]["id"] == result["id"]
    record = eval_db.writer.execute("SELECT * FROM search_eval_run").fetchone()
    assert "비공개" not in json.dumps(dict(record), ensure_ascii=False)
    assert all(isinstance(v, (float, int, dict)) for v in json.loads(record["timings"]).values())


def test_changed_configuration_is_evaluated_once_and_user_stage_survives(
    store: Store, eval_db: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    with store.batch() as conn:
        pass  # Defaults no longer need database registration.
        save_stage(
            default_config_store(),
            replace(load_stage(default_config_store(), "query_rewrite"), model="user-choice"),
        )
        pass  # Defaults no longer need database registration.
        assert load_stage(default_config_store(), "query_rewrite").model == "user-choice"
        add_mail(conn, 1, body="예산 프로젝트 검토 내용과 진행 상황을 충분히 공유합니다.")
    eval_db.writer.execute("INSERT INTO search_eval_question VALUES('a','예산','[1]','body','user',1)")
    fake = FakeEmbedding()
    run_index(indexer(store, fake)[0])
    runtime = SearchRuntime(Settings(data_dir=store.data_dir))
    monkeypatch.setattr(runtime, "service", lambda conn: SearchService(fake))
    assert runtime.evaluate_if_changed(store, eval_db)
    assert not runtime.evaluate_if_changed(store, eval_db)
    with store.batch() as conn:
        save_stage(
            default_config_store(),
            replace(load_stage(default_config_store(), "query_rewrite"), system_prompt="new content"),
        )
    assert runtime.evaluate_if_changed(store, eval_db)
    assert eval_db.writer.execute("SELECT count(*) FROM search_eval_run").fetchone()[0] == 2


def evaluation_mails(store: Store) -> SearchService:
    with store.batch() as conn:
        for mid in (1, 2, 3):
            add_mail(conn, mid, body="합성전용예산 검토 결과와 검토 의견을 길게 공유합니다.")
        conn.execute("INSERT INTO thread(id) VALUES(10),(20)")
        conn.execute(
            "INSERT INTO thread_member(mail_id,thread_id,link_basis)"
            " VALUES(1,10,'root'),(2,10,'root'),(3,20,'root')"
        )
    fake = FakeEmbedding()
    run_index(indexer(store, fake)[0])
    return SearchService(fake)


def test_run_evaluation_stores_extra_and_recent_results_returns_it(store: Store, eval_db: Store) -> None:
    search = evaluation_mails(store)
    eval_db.writer.execute(
        "INSERT INTO search_eval_question VALUES('a','합성전용예산','[1,2]','body','user',1)"
    )
    eval_db.writer.execute("INSERT INTO search_eval_question VALUES('b','없는용어','[2,3]','body','user',1)")
    result = run_evaluation(store.writer, search, eval_conn=eval_db.writer, mode="keyword")
    assert result["recall_at_10"] == 0.5
    assert result["all_recall_at_10"] == result["coverage_at_10"] == 0.5
    assert result["per_question"] == {
        "a": {"type": "body", "hit": True, "all": True, "coverage": 1.0, "threads": 1},
        "b": {"type": "body", "hit": False, "all": False, "coverage": 0.0, "threads": 2},
    }
    row = eval_db.writer.execute("SELECT * FROM search_eval_run").fetchone()
    extra = json.loads(row["extra"])
    assert extra["all_recall_at_10"] == 0.5
    assert extra["coverage_at_10"] == 0.5
    assert extra["multi"]["count"] == 2
    assert extra["cross_thread"]["count"] == 1
    assert extra["cross_thread"]["all_recall_at_10"] == 0.0
    latest = recent_results(eval_db.writer)[0]
    assert latest["extra"] == result["extra"] == extra
    assert latest["by_type"] == result["by_type"]
    assert latest["all_recall_at_10"] == result["all_recall_at_10"]
    assert "per_question" not in latest
    assert "per_question" not in extra
    assert "합성전용예산" not in json.dumps(dict(row), ensure_ascii=False)


def test_evaluation_matches_restored_evidence_at_its_rank_and_counts_each_answer_once(
    store: Store, eval_db: Store
) -> None:
    evaluation_mails(store)
    with store.batch() as conn:
        conn.execute("UPDATE mail SET is_restored=1 WHERE id IN (2,3)")
        conn.execute("UPDATE thread_member SET thread_id=20 WHERE mail_id=2")
        for parent, child in ((1, 2), (2, 3), (3, 2)):
            conn.execute(
                "INSERT INTO body_block(mail_id,seq,kind,text_md,quoted_mail_id)"
                " VALUES (?,1,'quote','복원 테스트',?)",
                (parent, child),
            )

    class RankedSearch(SearchService):
        def search(self, conn: sqlite3.Connection, question: str, **kwargs: object) -> dict[str, object]:
            return {
                "mail_ids": [98, 3] if question == "복원만" else [3, 1],
                "threads": [{"thread_id": 20, "score": 1.0}],
                "timings": {},
                "skipped": {},
            }

    result = run_evaluation(
        store.writer,
        RankedSearch(FakeEmbedding()),
        eval_conn=eval_db.writer,
        questions=[("a", "quote", "복원만", [1]), ("b", "quote", "둘 다", [1, 99])],
    )
    assert result["mrr"] == 0.75
    assert result["strict_mrr"] == 0.25
    assert result["recall_at_10"] == 1.0
    assert result["strict_recall_at_10"] == 0.5
    assert result["per_question"]["b"]["coverage"] == 0.5
    assert result["extra"]["thread_hit_at_3"] == 1.0
    assert result["extra"]["strict_thread_hit_at_3"] == 0.0


def test_thread_metrics_hit_at_3_and_all_at_5(store: Store, eval_db: Store) -> None:
    evaluation_mails(store)
    candidates = {
        "단일 적중": [10],
        "4위": [30, 40, 50, 20],
        "여러 개 적중": [20, 30, 40, 50, 10],
        "여러 개 중 하나": [20, 30, 40, 50, 60],
    }

    class RankedSearch(SearchService):
        def search(self, conn: sqlite3.Connection, question: str, **kwargs: object) -> dict[str, object]:
            return {
                "mail_ids": [],
                "threads": [{"thread_id": tid, "score": 0.5} for tid in candidates[question]],
                "timings": {},
                "skipped": {},
            }

    result = run_evaluation(
        store.writer,
        RankedSearch(FakeEmbedding()),
        eval_conn=eval_db.writer,
        questions=[
            ("a", "body", "단일 적중", [1, 2]),
            ("b", "body", "4위", [3]),
            ("c", "body", "여러 개 적중", [1, 2, 3]),
            ("d", "body", "여러 개 중 하나", [1, 3]),
        ],
    )
    assert result["recall_at_10"] == 0.0
    assert result["extra"]["thread_hit_at_3"] == 0.75
    assert result["extra"]["thread_all_at_5"] == 0.5
    assert recent_results(eval_db.writer)[0]["extra"] == result["extra"]


def test_run_evaluation_with_given_questions_does_not_touch_question_table(
    store: Store, eval_db: Store
) -> None:
    search = evaluation_mails(store)
    eval_db.writer.execute("INSERT INTO search_eval_question VALUES('old','없는용어','[1]','body','user',1)")
    before = [tuple(row) for row in eval_db.writer.execute("SELECT * FROM search_eval_question")]
    result = run_evaluation(
        store.writer,
        search,
        eval_conn=eval_db.writer,
        mode="keyword",
        questions=[("external", "reply_context", "합성전용예산", [1, 3])],
    )
    assert result["count"] == 1 and result["recall_at_10"] == 1.0
    assert result["per_question"]["external"]["threads"] == 2
    assert [tuple(row) for row in eval_db.writer.execute("SELECT * FROM search_eval_question")] == before
    with pytest.raises(ValueError, match="비었"):
        run_evaluation(store.writer, search, eval_conn=eval_db.writer, questions=[])


def test_migration_adds_extra_with_default_for_old_rows(tmp_path: Path) -> None:
    from contextlib import closing

    from mailmgr.app.assembly import MIGRATIONS, open_eval_store, open_store

    from ..qa.legacy_schema import LEGACY_SEARCH_EVAL_MIGRATIONS

    data = tmp_path / "old-data"
    with closing(Store(data)) as store:
        store.migrate([*MIGRATIONS, LEGACY_SEARCH_EVAL_MIGRATIONS[0]])
        store.writer.execute("INSERT INTO search_eval_run VALUES(1,'2026-01-01','{}',0.5,0.25,'{}','{}')")
    open_store(data).close()
    with closing(open_eval_store(data)) as evaluation:
        assert evaluation.writer.execute("SELECT extra FROM search_eval_run").fetchone()[0] == "{}"
        assert recent_results(evaluation.writer)[0]["recall_at_10"] == 0.5
        assert recent_results(evaluation.writer)[0]["extra"] == {}
        with pytest.raises(sqlite3.IntegrityError):
            evaluation.writer.execute("UPDATE search_eval_run SET extra=NULL")
