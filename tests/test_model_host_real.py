"""선택 실행: 기존 구현과 수치·Kiwi 결과 비교 및 실제 파이프 왕복 시간."""

from __future__ import annotations

import gc
import json
import os
from pathlib import Path
from statistics import median
from time import perf_counter, sleep

import pytest

from mailmgr.app.model_host import ModelHost, RemoteEmbedding, RemoteTokenizer

pytestmark = pytest.mark.skipif(os.environ.get("MAILMGR_TEST_EMBED") != "1", reason="선택 실제 모델 시험")


@pytest.mark.timing
def test_real_gpu_unload_collects_cycles_without_restart(tmp_path: Path) -> None:
    import torch

    if not torch.cuda.is_available():
        pytest.skip("CUDA 필요")
    host = ModelHost(tmp_path, options={"warm_embedding": True})
    rounds = []
    try:
        started = perf_counter()
        host.start()
        while not host.status().get("kiwi_ready"):
            assert perf_counter() - started < 60, host.status()
            sleep(0.01)
        kiwi_seconds = perf_counter() - started
        tick = perf_counter()
        host.call("tokenizer.analyze", "합성 예산 검토")
        first_analysis_seconds = perf_counter() - tick
        assert host.wait_query(120), host.status()
        generation = host._generation
        for _ in range(3):
            host.call("embedding.preload", weights=True, lane="ingest")
            host.call("embedding.encode_documents", ["합성 GPU 메모리 반환 시험 문장"] * 8, lane="ingest")
            before = host.status()["gpu_reserved_gb"]
            tick = perf_counter()
            host.unload_gpu("embedding")
            rounds.append(
                {
                    "before_gb": before,
                    "after_gb": host.status().get("gpu_reserved_gb", 0),
                    "seconds": perf_counter() - tick,
                    "restarted": host._generation != generation,
                }
            )
        metrics = {
            "start_to_kiwi_ready_seconds": kiwi_seconds,
            "first_kiwi_analysis_seconds": first_analysis_seconds,
            "rounds": rounds,
        }
        print(json.dumps(metrics))
        if destination := os.environ.get("MAILMGR_GPU_UNLOAD_METRICS"):
            Path(destination).write_text(json.dumps(metrics, indent=2), encoding="utf-8")
        for row in rounds:
            assert row["after_gb"] < row["before_gb"] - 0.01
            assert not row["restarted"]
            assert row["seconds"] < 1
        assert host.wait_query(0), "GPU 내리기 뒤에도 CPU 검색 사본은 유지한다"
    finally:
        host.close()


def test_real_model_equivalence_and_roundtrip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    monkeypatch.setenv("TRANSFORMERS_OFFLINE", "1")
    from mailmgr.core.embedding import LocalEmbedding
    from mailmgr.features.search.adapters.kiwi import KiwiTokenizer

    text = "합성 예산 검토 자료의 프로젝트 일정과 납품 수량 120개를 확인합니다."
    direct = LocalEmbedding()
    kiwi = KiwiTokenizer()
    count = direct.count_tokens(text)
    analysis = kiwi.analyze(text)
    grams = kiwi.gram_phrases(text)
    file_tokens = kiwi.file_keyword_tokens(text, "합성 첨부 자료", direct.count_tokens)
    cpu_vector = direct.encode_query(text, prefer_cpu=True)
    documents = direct.encode_documents([text])
    gpu_vector = direct.encode_query(text)
    direct.unload()
    del direct, kiwi
    gc.collect()

    host = ModelHost(tmp_path, options={"warm_embedding": True})
    try:
        started = perf_counter()
        host.start()
        assert host.wait_query(120), host.status()
        startup_seconds = perf_counter() - started
        embedding, tokenizer = RemoteEmbedding(host), RemoteTokenizer(host)
        assert embedding.count_tokens(text) == count
        assert tokenizer.analyze(text) == analysis
        assert tokenizer.gram_phrases(text) == grams
        assert tokenizer.file_keyword_tokens(text, "합성 첨부 자료", embedding.count_tokens) == file_tokens
        assert embedding.encode_query(text, prefer_cpu=True) == pytest.approx(cpu_vector, abs=1e-6)
        assert embedding.encode_documents([text])[0] == pytest.approx(documents[0], abs=1e-6)
        assert embedding.encode_query(text) == pytest.approx(gpu_vector, abs=1e-6)

        def timing(call: object, repeats: int = 10) -> float:
            values = []
            for _ in range(repeats):
                start = perf_counter()
                call()  # type: ignore[operator]
                values.append(perf_counter() - start)
            return median(values)

        def uncached_count() -> None:
            embedding._counts.clear()
            embedding.count_tokens(text)

        metrics = {
            "startup_ready_seconds": startup_seconds,
            "query_gpu_roundtrip_seconds": timing(lambda: embedding.encode_query(text)),
            "query_cpu_roundtrip_seconds": timing(lambda: embedding.encode_query(text, prefer_cpu=True)),
            "count_uncached_roundtrip_seconds": timing(uncached_count),
            "count_cached_seconds": timing(lambda: embedding.count_tokens(text)),
            "token_count": count,
            "model": embedding.model_name,
        }
        if destination := os.environ.get("MAILMGR_MODEL_METRICS"):
            path = Path(destination)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(metrics, indent=2), encoding="utf-8")
        embedding.unload()
        assert host.wait_query(120), host.status()
        assert not host.status().get("embedding_loaded", False)
        assert embedding.encode_query(text, prefer_cpu=True) == pytest.approx(cpu_vector, abs=1e-6)
        print(json.dumps(metrics))
    finally:
        host.close()
