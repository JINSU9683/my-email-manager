from __future__ import annotations

import json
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


def test_sample_96_qa_message_ids_resolve_idempotently(store: Store) -> None:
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
        assert import_sample_questions(conn, RELEASE) == 96
        assert import_sample_questions(conn, RELEASE) == 96
    assert store.writer.execute("SELECT count(*) FROM search_eval_question").fetchone()[0] == 96
    question = store.writer.execute("SELECT * FROM search_eval_question WHERE id='QA-S01-01'").fetchone()
    assert json.loads(question["answer_mail_ids"]) == [ids["S01-M03"]]


def test_sample_import_skips_followup_conversations(store: Store, tmp_path: Path) -> None:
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
    assert import_sample_questions(store.writer, tmp_path) == 96
    assert store.writer.execute("SELECT count(*) FROM search_eval_question").fetchone()[0] == 96


def test_missing_sample_evidence_does_not_partially_import(store: Store) -> None:
    if not RELEASE.exists():
        pytest.skip("샘플 배포본 없음")
    with pytest.raises(ValueError, match="근거"):
        import_sample_questions(store.writer, RELEASE)
    assert store.writer.execute("SELECT count(*) FROM search_eval_question").fetchone()[0] == 0


def test_evaluation_saves_metrics_and_no_mail_or_question_text(store: Store) -> None:
    with store.batch() as conn:
        add_mail(conn, 1, body="비공개예산 측정 결과와 검토 의견을 길게 공유합니다.")
        conn.execute("INSERT INTO search_eval_question VALUES('a','비공개예산','[1]','body','user',1)")
        conn.execute("INSERT INTO search_eval_question VALUES('disabled','없는질문','[9]','body','user',0)")
    fake = FakeEmbedding()
    run_index(indexer(store, fake)[0])
    result = run_evaluation(store.writer, SearchService(fake), mode="keyword")
    assert result["recall_at_10"] == 1 and result["mrr"] == 1
    assert result["timings"]["count"] == 1
    assert recent_results(store.writer)[0]["id"] == result["id"]
    record = store.writer.execute("SELECT * FROM search_eval_run").fetchone()
    assert "비공개" not in json.dumps(dict(record), ensure_ascii=False)
    assert all(isinstance(v, (float, int, dict)) for v in json.loads(record["timings"]).values())


def test_changed_configuration_is_evaluated_once_and_user_stage_survives(
    store: Store, monkeypatch: pytest.MonkeyPatch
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
        conn.execute("INSERT INTO search_eval_question VALUES('a','예산','[1]','body','user',1)")
    fake = FakeEmbedding()
    run_index(indexer(store, fake)[0])
    runtime = SearchRuntime(Settings(data_dir=store.data_dir))
    monkeypatch.setattr(runtime, "service", lambda conn: SearchService(fake))
    assert runtime.evaluate_if_changed(store)
    assert not runtime.evaluate_if_changed(store)
    with store.batch() as conn:
        save_stage(
            default_config_store(),
            replace(load_stage(default_config_store(), "query_rewrite"), system_prompt="new content"),
        )
    assert runtime.evaluate_if_changed(store)
    assert store.writer.execute("SELECT count(*) FROM search_eval_run").fetchone()[0] == 2
