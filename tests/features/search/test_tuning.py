"""실제 샘플·로컬 모델 조정. MAILMGR_TEST_TUNING=1일 때만 실행한다."""

from __future__ import annotations

import json
import os
import random
import re
import shutil
from collections import defaultdict
from dataclasses import replace
from pathlib import Path
from time import perf_counter
from typing import Any

import pytest

from mailmgr.app.assembly import handlers, open_store
from mailmgr.app.config import Settings
from mailmgr.app.search_runtime import SearchRuntime
from mailmgr.core.config import default_config_store
from mailmgr.core.jobs import JobRunner, JobState
from mailmgr.features.ingestion.pst_job import PST_CAPTURE, PstCaptureJob, register_pst
from mailmgr.features.search.adapters.reranker import LocalReranker, RerankerUnavailable
from mailmgr.features.search.domain.query import Filters, SearchTuning, metrics, rrf, tuning_summary
from mailmgr.features.search.evaluation import import_sample_questions
from mailmgr.features.search.query import SearchService, _Request
from mailmgr.features.triage.service import set_override

pytestmark = pytest.mark.skipif(os.environ.get("MAILMGR_TEST_TUNING") != "1", reason="실제 모델 조정 옵트인")
ROOT = Path(__file__).resolve().parents[3]
SCRATCH = Path(
    r"C:\Users\jinsu\AppData\Local\Temp\claude\c9258a94c9dfcc0c"
    r"\72f0eefb-51b2-4976-9f39-afdb02cafdde\scratchpad"
)
SEED = 20261109


def _split(questions: list[Any]) -> tuple[set[str], set[str]]:
    rng = random.Random(SEED)  # noqa: S311 - 재현 가능한 층화 분할
    groups: dict[str, list[str]] = defaultdict(list)
    for q in questions:
        groups[q["type"]].append(q["id"])
    halves: tuple[set[str], set[str]] = (set(), set())
    for kind in sorted(groups):
        ids = groups[kind]
        rng.shuffle(ids)
        first = 0 if len(halves[0]) <= len(halves[1]) else 1
        for i, qid in enumerate(ids):
            halves[(first + i) % 2].add(qid)
    return halves


def test_tuning(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    monkeypatch.setenv("HF_HUB_DISABLE_TELEMETRY", "1")
    # 명시한 임시 폴더는 재실행 시 원천 사본·색인을 재사용한다. 원본 PST에는 쓰지 않는다.
    root = Path(os.environ.get("MAILMGR_TUNING_DATA", str(tmp_path)))
    root.mkdir(parents=True, exist_ok=True)
    copied = root / "release"
    if not copied.exists():
        shutil.copytree(ROOT / "pst_sample" / "2026-11-08_v1.0.0", copied)
    store = open_store(root / "data")
    runtime = SearchRuntime(Settings(data_dir=store.data_dir))
    report: dict[str, Any] = {"seed": SEED, "notes": []}
    try:
        conn = store.writer
        if not conn.execute("SELECT 1 FROM index_chunk LIMIT 1").fetchone():
            with store.batch():
                source = register_pst(conn, next(copied.glob("*.pst")))
            capture = PstCaptureJob(store.blobs)
            jobs = dict(handlers(store, runtime.settings, None, runtime))
            jobs[PST_CAPTURE] = capture
            runner = JobRunner(store, jobs)
            try:
                for kind in (PST_CAPTURE, "ingestion.normalize"):
                    jid = runner.submit(kind, {"source_id": source} if kind == PST_CAPTURE else {})
                    assert runner.run(jid) == JobState.DONE, runner._load(jid)["error"]
                with store.batch():
                    for row in conn.execute("SELECT id FROM mail").fetchall():
                        set_override(conn, row[0], "indexed")
                for kind in ("attachments.extract", "search.index"):
                    print("tuning prepare:", kind, flush=True)
                    jid = runner.submit(kind)
                    assert runner.run(jid) == JobState.DONE, runner._load(jid)["error"]
            finally:
                capture.close()
                runtime.release_build()
        assert import_sample_questions(conn, copied) == 96
        questions = conn.execute(
            "SELECT * FROM search_eval_question WHERE source='sample' ORDER BY id"
        ).fetchall()
        train, holdout = _split(questions)
        report["split"] = {"train": sorted(train), "holdout": sorted(holdout)}
        base = SearchTuning(
            bm25=(3.0, 1.0, 0.7, 0.5, 0.5),
            rrf_k=60,
            keyword_weight=1.0,
            variant_weight=0.7,
            rerank_limit=30,
        )
        service = runtime.service(conn)
        service.tuning = base
        # 목록만 한 번 수집한다. 조정 반복에서 LLM·모델을 다시 부르지 않는다.
        candidate_path = root / "candidate_lists.json"
        cached: dict[str, Any] = json.loads(candidate_path.read_text()) if candidate_path.exists() else {}
        bm25s = [(3.0, 1.0, 0.7, 0.5, 0.5), (3.0, 1.0, 1.5, 0.5, 0.5), (1.0, 1.0, 1.0, 0.25, 0.25)]
        for i, q in enumerate(questions):
            if q["id"] in cached:
                continue
            req = _Request(service, conn, Filters(), [])
            vector = req.vector(q["question"])
            keywords = []
            for bm in bm25s:
                service.tuning = replace(base, bm25=bm)
                keywords.append(req.keyword(q["question"]))
            cached[q["id"]] = {"vector": vector, "keywords": keywords}
            if i % 24 == 0:
                print("tuning candidates:", i, flush=True)
        service.tuning = base
        candidate_path.write_text(json.dumps(cached), encoding="utf-8")

        def evaluate(tuning: SearchTuning, bm: int, subset: set[str] | None = None) -> dict[str, Any]:
            rows = []
            for q in questions:
                if subset is not None and q["id"] not in subset:
                    continue
                c = cached[q["id"]]
                ranking = [
                    m
                    for m, _ in rrf(
                        [(c["keywords"][bm], tuning.keyword_weight), (c["vector"], tuning.vector_weight)],
                        tuning,
                    )
                ]
                rows.append((q["type"], ranking, json.loads(q["answer_mail_ids"])))
            return metrics(rows)

        trials = []
        for bm, weights in enumerate(bm25s):
            for keyword_weight in (0.25, 0.5, 0.75, 1.0):
                for k in (10, 30, 60, 100):
                    tuned = replace(base, bm25=weights, keyword_weight=keyword_weight, rrf_k=k)
                    result = evaluate(tuned, bm, train)
                    trials.append((result["recall_at_10"], result["mrr"], tuned, bm))
        # 동점에서는 기존 값에 가까운 설정을 먼저 선택한다. holdout은 선택에 쓰지 않는다.
        trials.sort(key=lambda t: (t[0], t[1], -abs(t[2].rrf_k - 60), -t[3]), reverse=True)
        _, _, selected, bm = trials[0]
        report["selected"] = tuning_summary(selected)
        report["rrf"] = {
            name: {"baseline": evaluate(base, 0, ids), "tuned": evaluate(selected, bm, ids)}
            for name, ids in (("train", train), ("holdout", holdout), ("all", None))
        }
        report["regressions"] = []
        for q in questions:
            c = cached[q["id"]]
            answers = set(json.loads(q["answer_mail_ids"]))
            old = [m for m, _ in rrf([(c["keywords"][0], 1), (c["vector"], 1)], base)]
            if set(c["vector"][:10]) & answers and not set(old[:10]) & answers:
                report["regressions"].append(
                    {
                        "id": q["id"],
                        "type": q["type"],
                        "vector_ranks": [i + 1 for i, m in enumerate(c["vector"]) if m in answers],
                        "keyword_ranks": [i + 1 for i, m in enumerate(c["keywords"][0]) if m in answers],
                        "rrf_ranks": [i + 1 for i, m in enumerate(old) if m in answers],
                    }
                )

        rewritten: dict[str, Any] = {}

        def benchmark(label: str, *, reranker: Any = None, rewrite: bool = False) -> dict[str, Any]:
            measured = SearchService(
                runtime.embedding,
                tuning=selected,
                reranker=reranker,
                rewrite_call=runtime.rewrite if rewrite else None,
            )
            rows, totals, omissions = [], defaultdict(float), defaultdict(int)
            for i, q in enumerate(questions):
                result = measured.search(conn, q["question"], rewrite=rewrite, rerank=reranker is not None)
                if rewrite:
                    rewritten[q["id"]] = result["rewrite"]
                rows.append((q["type"], result["mail_ids"], json.loads(q["answer_mail_ids"])))
                for key, value in result["timings"].items():
                    totals[key] += value
                for key in result["skipped"]:
                    omissions[key] += 1
                if i % 24 == 0:
                    print("tuning benchmark:", label, i, flush=True)
            return {
                **metrics(rows),
                "timings": {k: v / len(rows) for k, v in totals.items()},
                "skipped": dict(omissions),
                "train": metrics([r for q, r in zip(questions, rows, strict=True) if q["id"] in train]),
                "holdout": metrics([r for q, r in zip(questions, rows, strict=True) if q["id"] in holdout]),
            }

        report["comparison"] = {"RRF": benchmark("RRF")}
        (SCRATCH / "p1_tuning_partial.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
        import torch

        for name in ("nlpai-lab/KURE-Reranker-nano", "Qwen/Qwen3-Reranker-4B"):
            model = LocalReranker(name)
            torch.cuda.reset_peak_memory_stats()
            started = perf_counter()
            try:
                # KURE가 CPU에 있는 정상 검색 경로의 기준. 별도 동시 적재는 아래에 기록한다.
                model.score("synthetic benchmark", ["synthetic document"])
                load_seconds = perf_counter() - started
                report["comparison"][name] = benchmark(name, reranker=model)
                report["comparison"][name]["load_seconds"] = load_seconds
                report["comparison"][name]["peak_gpu_mib"] = torch.cuda.max_memory_allocated() / 2**20
            except (RerankerUnavailable, torch.OutOfMemoryError) as exc:
                report["comparison"][name] = {
                    "unavailable": type(exc).__name__,
                    "peak_gpu_mib": torch.cuda.max_memory_allocated() / 2**20,
                }
            finally:
                model.unload()
            (SCRATCH / "p1_tuning_partial.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
        report["comparison"]["rewrite+RRF"] = benchmark("rewrite", rewrite=True)
        variant_lists = {}
        service.tuning = selected
        for q in questions:
            transformed = rewritten[q["id"]]
            # 가중치만 비교하는 대조 실험. 실제 변환+필터 경로는 위 benchmark에서 측정한다.
            req = _Request(service, conn, Filters(), [])
            variant_lists[q["id"]] = [
                (req.keyword(query), req.vector(query))
                for query in (transformed["query"], *transformed["variants"])
            ]
        variant_trials = []
        for weight in (0.35, 0.7, 1.0):
            rows = []
            for q in questions:
                lists = []
                for i, (kw, vec) in enumerate(variant_lists[q["id"]]):
                    factor = 1 if i == 0 else weight
                    lists.extend([(kw, factor * selected.keyword_weight), (vec, factor)])
                ranking = [m for m, _ in rrf(lists, selected)]
                rows.append((q["type"], ranking, json.loads(q["answer_mail_ids"])))
            train_metrics = metrics([r for q, r in zip(questions, rows, strict=True) if q["id"] in train])
            holdout_metrics = metrics([r for q, r in zip(questions, rows, strict=True) if q["id"] in holdout])
            variant_trials.append({"weight": weight, "train": train_metrics, "holdout": holdout_metrics})
        report["variant_trials"] = variant_trials
        best_variant = max(
            variant_trials,
            key=lambda r: (r["train"]["recall_at_10"], r["train"]["mrr"], -abs(r["weight"] - 0.7)),
        )
        report["selected"]["variant_weight"] = best_variant["weight"]
        (SCRATCH / "p1_tuning_measurements.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    finally:
        runtime.close()
        store.close()


def test_followup_tuning(monkeypatch: pytest.MonkeyPatch) -> None:
    """본 측정 뒤 최종 캐시·GPU 정책 및 후보 수를 같은 사본에서 확인한다."""
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    import torch

    root = Path(os.environ["MAILMGR_TUNING_DATA"])
    report_path = SCRATCH / "p1_tuning_measurements.json"
    report = json.loads(report_path.read_text(encoding="utf-8"))
    selected = SearchTuning(**{**report["selected"], "bm25": tuple(report["selected"]["bm25"])})
    store = open_store(root / "data")
    runtime = SearchRuntime(Settings(data_dir=store.data_dir))
    try:
        conn = store.writer
        questions = conn.execute(
            "SELECT * FROM search_eval_question WHERE source='sample' ORDER BY id"
        ).fetchall()
        train, holdout = _split(questions)
        # 앞의 변환 평가가 올린 Ollama 모델이 동시 적재 결과를 오염시키지 않게 한다.
        runtime._unload_ollama()
        co_model = LocalReranker()
        torch.cuda.reset_peak_memory_stats()
        try:
            runtime.embedding._load()
            co_model.score("synthetic benchmark", ["synthetic document"])
            report["co_residence"] = {"succeeded": True}
        except (RerankerUnavailable, torch.OutOfMemoryError) as exc:
            report["co_residence"] = {"succeeded": False, "error": type(exc).__name__}
        finally:
            report["co_residence"]["peak_allocated_mib"] = torch.cuda.max_memory_allocated() / 2**20
            report["co_residence"]["peak_reserved_mib"] = torch.cuda.max_memory_reserved() / 2**20
            report["co_residence"]["device_total_mib"] = (
                torch.cuda.get_device_properties(0).total_memory / 2**20
            )
            report["co_residence"]["fits_device_budget"] = (
                torch.cuda.max_memory_allocated() <= torch.cuda.get_device_properties(0).total_memory
            )
            co_model.unload()
            runtime.embedding.unload()
        print("tuning co-residence:", report["co_residence"], flush=True)
        report_path.write_text(json.dumps(report, indent=2), encoding="utf-8")

        model = LocalReranker("nlpai-lab/KURE-Reranker-nano")
        service = SearchService(runtime.embedding, tuning=selected)
        rows: dict[int, list[Any]] = {10: [], 20: [], 30: []}
        candidate_seconds = []
        try:
            for i, q in enumerate(questions):
                req = _Request(service, conn, Filters(), [])
                ranking = [
                    m
                    for m, _ in rrf(
                        [
                            (req.keyword(q["question"]), selected.keyword_weight),
                            (req.vector(q["question"]), selected.vector_weight),
                        ],
                        selected,
                    )
                ]
                extra = req.expand(ranking, q["question"])
                candidates = list(dict.fromkeys([*ranking[: selected.expansion_seeds], *extra, *ranking]))[
                    :30
                ]
                started = perf_counter()
                values = model.score(q["question"], [req.document(mid, q["question"]) for mid in candidates])
                candidate_seconds.append(perf_counter() - started)
                for limit in rows:
                    head = sorted(zip(candidates[:limit], values[:limit], strict=True), key=lambda p: -p[1])
                    ordered = [mid for mid, _ in head]
                    ordered.extend(mid for mid in [*ranking, *extra] if mid not in candidates[:limit])
                    rows[limit].append((q["type"], ordered, json.loads(q["answer_mail_ids"])))
                if i % 24 == 0:
                    print("tuning candidate limits:", i, flush=True)
            report["candidate_trials"] = {
                str(limit): {
                    "all": metrics(values),
                    "train": metrics([r for q, r in zip(questions, values, strict=True) if q["id"] in train]),
                    "holdout": metrics(
                        [r for q, r in zip(questions, values, strict=True) if q["id"] in holdout]
                    ),
                }
                for limit, values in rows.items()
            }
            chosen = max(
                rows,
                key=lambda limit: (
                    report["candidate_trials"][str(limit)]["train"]["recall_at_10"],
                    report["candidate_trials"][str(limit)]["train"]["mrr"],
                    -limit,
                ),
            )
            report["selected"]["rerank_limit"] = chosen
            report["nano_gpu_reranker_seconds"] = sum(candidate_seconds) / len(candidate_seconds)
        finally:
            model.unload()
        report_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    finally:
        runtime.close()
        store.close()


def test_rewrite_filters(monkeypatch: pytest.MonkeyPatch) -> None:
    import urllib.request
    from datetime import date

    from mailmgr.core.llm import load_stage
    from mailmgr.features.search.domain.query import parse_rewrite

    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    root = Path(os.environ["MAILMGR_TUNING_DATA"])
    runtime = SearchRuntime(Settings(data_dir=root / "data"))
    store = open_store(root / "data")
    try:
        stage = load_stage(default_config_store(), "query_rewrite")
        assert stage.endpoint == "ollama"
    finally:
        store.close()
    # 초기 적재와 의미 해석 품질을 분리한다. 실제 검색의 8초 제한·재시도 없음은 바꾸지 않는다.
    tick = perf_counter()
    request = urllib.request.Request(
        "http://127.0.0.1:11434/api/generate",
        data=json.dumps(
            {
                "model": stage.model,
                "prompt": "",
                "stream": False,
                "keep_alive": "5m",
                "options": {"num_ctx": stage.num_ctx},
            }
        ).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=60) as response:  # noqa: S310 - 고정 로컬 주소
        response.read()
    warmup_seconds = perf_counter() - tick
    checks = []
    probes = [
        ("relative_ko", "지난주 박지훈이 보낸 예산 승인 메일", "2026-11-02", "2026-11-08", "박지훈"),
        ("month_ko", "2026년 3월 김민수의 예산 검토 메일", "2026-03-01", "2026-03-31", "김민수"),
        (
            "dates_en",
            "Budget reviews from alice@example.com between 2026-03-01 and 2026-03-31",
            "2026-03-01",
            "2026-03-31",
            "alice@example.com",
        ),
    ]
    try:
        for label, question, start, end, person in probes:
            tick = perf_counter()
            result = parse_rewrite(
                runtime.rewrite(question, date(2026, 11, 9)), question, today=date(2026, 11, 9)
            )
            checks.append(
                {
                    "scenario": label,
                    "seconds": perf_counter() - tick,
                    "dates_correct": (result.filters.from_date, result.filters.to_date) == (start, end),
                    "person_correct": person in result.filters.people,
                    "translation_present": any(
                        re.search("[가-힣]" if label == "dates_en" else "[A-Za-z]", v)
                        for v in result.variants
                    ),
                }
            )
        path = SCRATCH / "p1_tuning_measurements.json"
        report = json.loads(path.read_text(encoding="utf-8"))
        report["filter_checks"] = checks
        report["filter_warmup_seconds"] = warmup_seconds
        report["filter_cold_start"] = (
            "동시 적재 시험 뒤 첫 직접 호출은 8초 ReadTimeout; 모델 사전 적재 후 품질 확인"
        )
        path.write_text(json.dumps(report, indent=2), encoding="utf-8")
        assert all(c["dates_correct"] and c["person_correct"] and c["translation_present"] for c in checks)
    finally:
        runtime.close()


def test_final_reranker_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    """최종 후보 10개 설정의 Qwen 지연만 두 문항으로 확인한다(전체 재평가는 하지 않는다)."""
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    from mailmgr.features.search.domain.query import recall_at_k

    root = Path(os.environ["MAILMGR_TUNING_DATA"])
    store = open_store(root / "data")
    runtime = SearchRuntime(Settings(data_dir=store.data_dir))
    model = LocalReranker()
    path = SCRATCH / "p1_tuning_measurements.json"
    report = json.loads(path.read_text(encoding="utf-8"))
    tuning = SearchTuning(**{**report["selected"], "bm25": tuple(report["selected"]["bm25"])})
    try:
        runtime._unload_ollama()
        questions = store.writer.execute(
            "SELECT * FROM search_eval_question WHERE source='sample' ORDER BY id"
        ).fetchall()
        train, holdout = _split(questions)
        probes = [
            next(q for q in questions if q["type"] == "english" and q["id"] in train),
            next(q for q in questions if q["type"] == "pdf_fact" and q["id"] in holdout),
        ]
        tick = perf_counter()
        model._load()
        report["final_qwen_load_seconds"] = perf_counter() - tick
        service = SearchService(runtime.embedding, tuning=tuning, reranker=model)
        measured = []
        for q in probes:
            result = service.search(store.writer, q["question"], rewrite=False)
            assert not result["skipped"]
            measured.append(
                {
                    "type": q["type"],
                    "timings": result["timings"],
                    "recall_at_10": recall_at_k(result["mail_ids"], json.loads(q["answer_mail_ids"])),
                }
            )
        report["final_qwen_probes"] = measured
        path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    finally:
        model.unload()
        runtime.close()
        store.close()


def test_final_rewrite_evaluation(monkeypatch: pytest.MonkeyPatch) -> None:
    """날짜 지시문 보강과 최종 가중치의 실제 변환 포함 경로만 재확인한다."""
    from mailmgr.features.search.evaluation import run_evaluation

    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    root = Path(os.environ["MAILMGR_TUNING_DATA"])
    store = open_store(root / "data")
    runtime = SearchRuntime(Settings(data_dir=store.data_dir))
    try:
        result = run_evaluation(store.writer, runtime.service(store.writer), rewrite=True, rerank=False)
        path = SCRATCH / "p1_tuning_measurements.json"
        report = json.loads(path.read_text(encoding="utf-8"))
        report.setdefault("rewrite_before_calendar_fix", report["comparison"]["rewrite+RRF"])
        report["comparison"]["rewrite+RRF"] = result
        report["calendar_prompt_revision"] = (
            "한국어 지난주·월 필터 시험 실패 뒤 달력 규칙 보강; 최종 96문항 재확인"
        )
        path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    finally:
        runtime.close()
        store.close()
