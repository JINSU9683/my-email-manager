"""검색 수용 기준을 샘플 PST 사본과 실제 KURE로 확인한다. MAILMGR_TEST_EVAL=1일 때만 돈다.

LLM(질의 변환)과 리랭커는 쓰지 않는다: 기본 검색 경로(조정한 RRF)만으로 기준을 지키는지 본다.
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest

from mailmgr.app.assembly import MIGRATIONS, handlers, open_eval_store, open_store
from mailmgr.app.config import Settings
from mailmgr.app.search_runtime import SearchRuntime
from mailmgr.core.jobs import JobRunner, JobState
from mailmgr.features.ingestion.pst_job import PST_CAPTURE, PstCaptureJob, register_pst
from mailmgr.features.search.evaluation import import_sample_questions, run_evaluation
from mailmgr.features.triage.service import set_override

pytestmark = pytest.mark.skipif(
    os.environ.get("MAILMGR_TEST_EVAL") != "1", reason="실제 검색 수용 시험 옵트인"
)
RELEASE = Path(__file__).resolve().parents[3] / "pst_sample" / "2026-11-08_v1.0.0"


def test_sample_search_acceptance(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    monkeypatch.setenv("HF_HUB_DISABLE_TELEMETRY", "1")
    if not RELEASE.exists():
        pytest.skip("샘플 배포본 없음")
    copied = tmp_path / "release"
    shutil.copytree(RELEASE, copied)
    store = open_store(tmp_path / "data")
    evaluation = open_eval_store(store.data_dir, store.config.config_dir)
    runtime = SearchRuntime(Settings(data_dir=store.data_dir))
    try:
        store.migrate(MIGRATIONS)
        with store.batch() as conn:
            source = register_pst(conn, next(copied.glob("*.pst")))
        capture = PstCaptureJob(store.blobs)
        jobs = dict(handlers(store, runtime.settings, None, runtime))
        jobs[PST_CAPTURE] = capture
        runner = JobRunner(store, jobs)
        for kind in (PST_CAPTURE, "ingestion.normalize"):
            jid = runner.submit(kind, {"source_id": source} if kind == PST_CAPTURE else {})
            assert runner.run(jid) == JobState.DONE, runner._load(jid)["error"]
        with store.batch() as conn:
            for row in conn.execute("SELECT id FROM mail").fetchall():
                set_override(conn, row[0], "indexed")
        for kind in ("attachments.extract", "search.index"):
            jid = runner.submit(kind)
            assert runner.run(jid) == JobState.DONE, runner._load(jid)["error"]
        capture.close()
        runtime.release_build()
        with evaluation.batch() as conn:
            assert import_sample_questions(conn, copied, mail_conn=store.writer) == 96
        service = runtime.service(store.writer)
        assert service.reranker is None  # 기본은 리랭커 끔

        result = run_evaluation(store.writer, service, eval_conn=evaluation.writer, mode="hybrid")
        # 조각 칸 분리(검색 v6) 뒤에도 조정 결과(2026-11-09, Recall@10 0.979)를 지킨다.
        assert result["recall_at_10"] >= 0.97, result["recall_at_10"]
        # 수용 기준: 한국어 질문으로 영어 메일을 찾는다(샘플 english 유형 전부 상위 10 안).
        assert result["by_type"]["english"]["recall_at_10"] == 1.0, result["by_type"]["english"]

        # 첨부를 빼고 찾으면 첨부 조각 위치가 결과에 나오지 않는다.
        questions = [
            r["question"] for r in evaluation.writer.execute("SELECT question FROM search_eval_question")
        ]
        for question in questions[:10]:
            body_only = service.search(store.writer, question, rewrite=False, attachments=False)
            assert all(
                item["location"] is None or item["location"]["owner_kind"] == "mail"
                for item in body_only["items"]
            )
        print(
            json.dumps(
                {
                    "recall_at_10": result["recall_at_10"],
                    "mrr": result["mrr"],
                    "english": result["by_type"]["english"],
                    "timings": result["timings"],
                },
                ensure_ascii=False,
            ),
            flush=True,
        )
    finally:
        runtime.close()
        evaluation.close()
        store.close()
