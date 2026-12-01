"""샘플 사본에 합성 메일을 더하는 검색 규모 기준선(실제 로컬 임베딩만 사용).

MAILMGR_TEST_SCALE=1 MAILMGR_TEST_EMBED=1 MAILMGR_SCALE_SAMPLE=<데이터 폴더>로 켠다.
먼저 search eval --import-sample로 문항을 채운, 실행 중이지 않은 저장소를 지정한다.
MAILMGR_SCALE_COUNT(기본 50000), MAILMGR_SCALE_RESULT로 크기와 결과 경로를 정한다.
"""

from __future__ import annotations

import json
import os
import shutil
import time
from pathlib import Path

import pytest

from mailmgr.app.assembly import open_eval_store, open_store, pin_embedding
from mailmgr.core.embedding import LocalEmbedding
from mailmgr.core.jobs import GpuLease, JobRunner, JobState
from mailmgr.features.ingestion.com_job import COM_CAPTURE, ComCaptureJob, register_outlook
from mailmgr.features.ingestion.normalize import NORMALIZE, NormalizeJob
from mailmgr.features.search.evaluation import run_evaluation
from mailmgr.features.search.query import SearchService
from mailmgr.features.search.service import INDEX, IndexJob
from mailmgr.features.triage.service import current_state, set_override

from .synthetic import INBOX, SyntheticMailbox

pytestmark = pytest.mark.skipif(
    os.environ.get("MAILMGR_TEST_SCALE") != "1"
    or os.environ.get("MAILMGR_TEST_EMBED") != "1"
    or not os.environ.get("MAILMGR_SCALE_SAMPLE"),
    reason="검색 규모 측정은 SCALE·EMBED 옵트인과 MAILMGR_SCALE_SAMPLE이 모두 필요합니다",
)


def test_search_scale(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    count = int(os.environ.get("MAILMGR_SCALE_COUNT", "50000"))
    assert count > 0
    sample = Path(os.environ["MAILMGR_SCALE_SAMPLE"]).resolve()
    assert (sample / "mail.db").is_file()
    data_dir = (tmp_path / "search-scale").resolve()
    result_path = Path(os.environ.get("MAILMGR_SCALE_RESULT", str(tmp_path / "search-scale.json"))).resolve()
    assert not data_dir.is_relative_to(sample)
    assert not result_path.is_relative_to(sample), "원본 샘플 폴더에는 결과를 쓰지 않습니다"
    shutil.copytree(sample, data_dir, ignore=shutil.ignore_patterns("run.lock"))
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    monkeypatch.setenv("TRANSFORMERS_OFFLINE", "1")
    monkeypatch.setenv("HF_HUB_DISABLE_TELEMETRY", "1")
    store = open_store(data_dir)
    evaluation = open_eval_store(store.data_dir, store.config.config_dir)
    embedding = LocalEmbedding()
    capture = None
    try:
        assert (
            evaluation.writer.execute("SELECT count(*) FROM search_eval_question WHERE enabled=1").fetchone()[
                0
            ]
            > 0
        )
        model = store.writer.execute("SELECT value FROM setting WHERE key='embedding.model'").fetchone()
        assert model is not None, "샘플 저장소의 임베딩 모델을 먼저 고정해야 합니다"
        embedding.configure(json.loads(model[0]))
        initial_count = store.writer.execute("SELECT count(*) FROM mail").fetchone()[0]
        box = SyntheticMailbox(count)
        capture = ComCaptureJob(store.blobs, lambda: (box, lambda: None), pause=0, now=lambda: box.now)
        lease = GpuLease({"embedding": embedding.unload})
        runner = JobRunner(
            store,
            {
                COM_CAPTURE: capture,
                NORMALIZE: NormalizeJob(store.blobs),
                INDEX: IndexJob(embedding, current_state, pin_embedding, lease),
            },
        )

        def run_job(kind: str, params: dict | None = None) -> None:
            jid = runner.submit(kind, params or {})
            assert runner.run(jid) == JobState.DONE
            assert (
                store.writer.execute(
                    "SELECT count(*) FROM job_failure WHERE job_id=? AND resolved=0", (jid,)
                ).fetchone()[0]
                == 0
            )

        with store.batch() as conn:
            source = register_outlook(conn, box, [INBOX])
        run_job(COM_CAPTURE, {"source_id": source, "mode": "full", "fetch_limit": count})
        run_job(NORMALIZE)
        assert box.fetched == count
        assert store.writer.execute("SELECT count(*) FROM mail").fetchone()[0] >= initial_count + count
        with store.batch() as conn:
            added = conn.execute(
                "SELECT id FROM mail WHERE internet_message_id LIKE '<scale-%@example.test>'"
            ).fetchall()
            assert len(added) == count
            for row in added:
                set_override(conn, row[0], "indexed")
        started = time.perf_counter()
        run_job(INDEX)
        index_seconds = time.perf_counter() - started
        assert (
            store.writer.execute(
                "SELECT count(*) FROM mail m JOIN index_source i"
                " ON i.owner_kind='mail' AND i.owner_key=CAST(m.id AS TEXT)"
                " WHERE m.internet_message_id LIKE '<scale-%@example.test>'"
            ).fetchone()[0]
            == count
        )
        embedding.preload_query()
        measured = run_evaluation(
            store.writer, SearchService(embedding), eval_conn=evaluation.writer, rewrite=False, rerank=False
        )
        result = {
            key: measured[key]
            for key in (
                "count",
                "recall_at_10",
                "mrr",
                "all_recall_at_10",
                "coverage_at_10",
                "by_type",
                "multi",
                "cross_thread",
                "timings",
                "per_question",
            )
        }
        result.update(synthetic_count=count, index_seconds=index_seconds)
        result_path.parent.mkdir(parents=True, exist_ok=True)
        result_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    finally:
        if capture is not None:
            capture.close()
        embedding.unload()
        evaluation.close()
        store.close()
