"""샘플 PST 사본 + 실제 KURE. 로컬 Ollama 요청은 이 옵트인 시험에서만 한다."""

from __future__ import annotations

import json
import os
import shutil
import urllib.request
from pathlib import Path

import pytest

from mailmgr.app.assembly import MIGRATIONS, handlers, open_eval_store, open_store
from mailmgr.app.config import Settings
from mailmgr.app.search_runtime import SearchRuntime
from mailmgr.core.jobs import JobRunner, JobState
from mailmgr.features.ingestion.pst_job import PST_CAPTURE, PstCaptureJob, register_pst
from mailmgr.features.search.evaluation import import_sample_questions, run_evaluation
from mailmgr.features.triage.service import set_override

pytestmark = pytest.mark.skipif(os.environ.get("MAILMGR_TEST_EVAL") != "1", reason="실제 검색 기준선 옵트인")
RELEASE = Path(__file__).resolve().parents[3] / "pst_sample" / "2026-11-08_v1.0.0"
REPORT = Path(
    r"C:\Users\jinsu\AppData\Local\Temp\claude\c9258a94c9dfcc0c"
    r"\72f0eefb-51b2-4976-9f39-afdb02cafdde\scratchpad\p1_baseline.md"
)


def test_sample_baselines(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    monkeypatch.setenv("HF_HUB_DISABLE_TELEMETRY", "1")
    if not RELEASE.exists():
        pytest.skip("샘플 배포본 없음")
    copied = tmp_path / "release"
    shutil.copytree(RELEASE, copied)
    store = open_store(tmp_path / "data")
    evaluation = open_eval_store(store.data_dir, store.config.config_dir)
    runtime = SearchRuntime(Settings(data_dir=store.data_dir))
    results = []
    omissions: list[str] = []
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
            print(f"baseline preparing: {kind}", flush=True)
            jid = runner.submit(kind)
            assert runner.run(jid) == JobState.DONE, runner._load(jid)["error"]
        capture.close()
        runtime.release_build()
        with evaluation.batch() as conn:
            assert import_sample_questions(conn, copied, mail_conn=store.writer) == 96
        service = runtime.service(store.writer)
        # 키워드·벡터·RRF 비교는 변환·리랭커 없이 측정한다.
        for mode in ("keyword", "vector", "hybrid"):
            print(f"baseline evaluating: {mode}", flush=True)
            results.append(run_evaluation(store.writer, service, eval_conn=evaluation.writer, mode=mode))
        from huggingface_hub import snapshot_download

        try:
            snapshot_download(runtime.reranker.model_name, local_files_only=True)
        except OSError:
            omissions.append("RRF+리랭커: Qwen3-Reranker-4B 모델이 로컬 캐시에 없어 생략")
        else:
            print("baseline evaluating: reranker", flush=True)
            results.append(run_evaluation(store.writer, service, eval_conn=evaluation.writer, rerank=True))
        try:
            with urllib.request.urlopen("http://127.0.0.1:11434/api/tags", timeout=2) as response:
                available = {m["name"] for m in json.load(response)["models"]}
        except OSError:
            available = set()
        if "gemma4:e4b" in available:
            print("baseline evaluating: rewrite", flush=True)
            results.append(
                run_evaluation(store.writer, service, eval_conn=evaluation.writer, rewrite=True, rerank=False)
            )
        else:
            omissions.append("질의 변환 포함: 로컬 Ollama 또는 gemma4:e4b가 없어 생략")
        lines = [
            "# P1 샘플 검색 기준선",
            "",
            "샘플 배포본 사본, 실제 PST 수집·정규화·첨부 추출·KURE 색인, QA 96문항.",
            "등재는 전부 indexed로 고정했고 이미지·첨부·메일 AI 해석은 생략했다. "
            "따라서 이미지 글자에 대한 품질은 이 기준선의 한계다.",
            "Recall@10은 스레드 접기 전 메일 기준 hit recall이다. "
            "시각은 초 단위 평균이며 첫 CPU 모델 로드 시간을 포함한다.",
            "",
            "|모드|변환|리랭커|Recall@10|MRR|평균 응답(초)|",
            "|---|---|---|---:|---:|---:|",
        ]
        for result in results:
            config = result["settings"]
            lines.append(
                f"|{config['mode']}|{config['rewrite']}|{config['rerank']}|"
                f"{result['recall_at_10']:.4f}|{result['mrr']:.4f}|{result['timings']['total']:.3f}|"
            )
        lines.extend(
            ["", "## 유형별", "", "|모드|변환|유형|문항|Recall@10|MRR|", "|---|---|---|---:|---:|---:|"]
        )
        for result in results:
            for kind, value in result["by_type"].items():
                lines.append(
                    f"|{result['settings']['mode']}|{result['settings']['rewrite']}|{kind}|"
                    f"{value['count']}|{value['recall_at_10']:.4f}|{value['mrr']:.4f}|"
                )
        lines.extend(
            [
                "",
                "## 단계별 평균 시간",
                "",
                "```json",
                json.dumps(
                    [{"settings": r["settings"], "timings": r["timings"]} for r in results],
                    ensure_ascii=False,
                    indent=2,
                ),
                "```",
                "",
                *omissions,
            ]
        )
        REPORT.parent.mkdir(parents=True, exist_ok=True)
        REPORT.write_text("\n".join(lines) + "\n", encoding="utf-8")
        assert len(results) >= 3
    finally:
        runtime.close()
        evaluation.close()
        store.close()
