from __future__ import annotations

import sys
import threading
from types import SimpleNamespace
from typing import Any

import pytest

from mailmgr.core.embedding import LocalEmbedding


@pytest.mark.parametrize("kind", ["embedding", "reranker"])
def test_unload_collects_model_cycles_before_emptying_cuda_cache(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    import gc
    import weakref

    from mailmgr.features.search.adapters.reranker import LocalReranker

    model = LocalEmbedding() if kind == "embedding" else LocalReranker()

    class CyclicWeights:
        def __init__(self):
            self.cycle = self

    weights = CyclicWeights()
    reference = weakref.ref(weights)
    model._model = weights
    del weights
    original_collect = gc.collect
    calls = []

    def collect():
        assert model._model is None
        calls.append("collect")
        return original_collect()

    def empty_cache():
        assert reference() is None, "CUDA 캐시 반환 전에 가중치 순환 참조가 남았다"
        calls.append("empty_cache")

    monkeypatch.setattr(gc, "collect", collect)
    monkeypatch.setitem(sys.modules, "torch", SimpleNamespace(cuda=SimpleNamespace(empty_cache=empty_cache)))
    model.unload()
    assert calls == ["collect", "empty_cache"]


class FakeModel:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def encode_query(self, text: str, **kwargs: object) -> Any:
        self.calls.append(text)
        return SimpleNamespace(tolist=lambda: [1.0] + [0.0] * 1023)


def test_query_reuses_gpu_model_and_uses_cpu_copy_after_unload(monkeypatch: pytest.MonkeyPatch) -> None:
    loaded: list[dict[str, object]] = []

    def factory(name: str, **kwargs: object) -> FakeModel:
        loaded.append(kwargs)
        return FakeModel()

    monkeypatch.setitem(sys.modules, "sentence_transformers", SimpleNamespace(SentenceTransformer=factory))
    monkeypatch.setitem(sys.modules, "torch", SimpleNamespace(cuda=SimpleNamespace(empty_cache=lambda: None)))
    model = LocalEmbedding()
    gpu = FakeModel()
    model._model = gpu  # type: ignore[assignment]
    assert len(model.encode_query("first")) == 1024
    assert gpu.calls == ["first"] and loaded == []
    model.unload()
    assert len(model.encode_query("second")) == 1024
    assert loaded[0]["device"] == "cpu"
    assert loaded[0]["model_kwargs"] == {"attn_implementation": "sdpa", "torch_dtype": "float32"}
    model.encode_query("third")
    assert len(loaded) == 1


def test_model_switch_clears_cpu_copy_and_tokenizer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "torch", SimpleNamespace(cuda=SimpleNamespace(empty_cache=lambda: None)))
    model = LocalEmbedding()
    model._cpu_model = FakeModel()  # type: ignore[assignment]
    model._tokenizer = object()
    model.configure("different")
    assert model.model_name == "different" and model._cpu_model is None and model._tokenizer is None


@pytest.mark.timing
def test_query_uses_warm_cpu_copy_during_background_inference() -> None:
    model = LocalEmbedding()
    model._cpu_model = FakeModel()  # type: ignore[assignment]
    entered, release = threading.Event(), threading.Event()

    def background() -> None:
        with model._lock:
            entered.set()
            release.wait(3)

    thread = threading.Thread(target=background)
    thread.start()
    try:
        assert entered.wait(1)
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor() as pool:
            assert len(pool.submit(model.encode_query, "foreground").result(timeout=1)) == 1024
    finally:
        release.set()
        thread.join()


def test_warmup_prepares_cpu_copy_even_when_gpu_model_is_loaded(monkeypatch: pytest.MonkeyPatch) -> None:
    cpu = FakeModel()
    monkeypatch.setitem(
        sys.modules, "sentence_transformers", SimpleNamespace(SentenceTransformer=lambda *a, **k: cpu)
    )
    model = LocalEmbedding()
    gpu = FakeModel()
    model._model = gpu  # type: ignore[assignment]
    model.encode_query("warmup", prefer_cpu=True)
    assert cpu.calls == ["warmup"] and gpu.calls == []
