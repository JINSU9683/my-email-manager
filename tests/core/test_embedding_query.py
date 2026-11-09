from __future__ import annotations

import sys
from types import SimpleNamespace
from typing import Any

import pytest

from mailmgr.core.embedding import LocalEmbedding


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
    model.encode_query("third")
    assert len(loaded) == 1


def test_model_switch_clears_cpu_copy_and_tokenizer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "torch", SimpleNamespace(cuda=SimpleNamespace(empty_cache=lambda: None)))
    model = LocalEmbedding()
    model._cpu_model = FakeModel()  # type: ignore[assignment]
    model._tokenizer = object()
    model.configure("different")
    assert model.model_name == "different" and model._cpu_model is None and model._tokenizer is None
