from __future__ import annotations

import threading
import time
from dataclasses import replace

import pytest

from mailmgr.core.store import Store
from mailmgr.features.search.domain.query import TUNING
from mailmgr.features.search.query import SearchService, _Request

from .conftest import FakeEmbedding, add_mail, indexer, run_index


def test_cancel_after_keyword_skips_vector_and_reranker(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    cancelled = False
    vector_calls = []

    def keyword(self: _Request, query: str) -> list[int]:
        nonlocal cancelled
        cancelled = True
        return []

    def check() -> None:
        if cancelled:
            raise InterruptedError("cancelled")

    monkeypatch.setattr(_Request, "keyword", keyword)
    monkeypatch.setattr(_Request, "vector", lambda *args: vector_calls.append(1))
    with pytest.raises(InterruptedError):
        SearchService(FakeEmbedding()).search(store.writer, "예산", check_cancel=check)
    assert vector_calls == []


def test_results_include_independent_ranks(store: Store) -> None:
    with store.batch() as conn:
        add_mail(conn, 1)
    fake = FakeEmbedding()
    run_index(indexer(store, fake)[0])
    result = SearchService(fake).search(store.writer, "예산", rewrite=False)
    assert result["items"]
    hit = result["items"][0]
    assert hit["keyword_rank"] == 1
    assert hit["semantic_rank"] == 1
    assert isinstance(hit["score"], float)


@pytest.mark.timing
def test_cancel_during_rewrite_returns_without_waiting(store: Store) -> None:
    started, release = threading.Event(), threading.Event()

    def rewrite(*args: object) -> str:
        started.set()
        release.wait(3)
        return "{}"

    def check() -> None:
        if started.is_set():
            raise InterruptedError("cancelled")

    service = SearchService(FakeEmbedding(), rewrite_call=rewrite, tuning=replace(TUNING, rewrite_timeout=2))
    tick = time.monotonic()
    try:
        with pytest.raises(InterruptedError):
            service.search(store.writer, "예산", check_cancel=check)
        assert time.monotonic() - tick < 0.5
    finally:
        release.set()


@pytest.mark.parametrize("boundary", ["vector", "expand", "reranker"])
def test_cancel_at_later_boundaries(store: Store, monkeypatch: pytest.MonkeyPatch, boundary: str) -> None:
    cancelled = False
    presented = []

    def check() -> None:
        if cancelled:
            raise InterruptedError("cancelled")

    def end(*args: object) -> list:
        nonlocal cancelled
        cancelled = True
        return [1] if boundary == "reranker" else []

    class Reranker:
        def score(self, query: str, docs: list[str]) -> list[float]:
            end()
            return [1.0]

        def unload(self) -> None:
            pass

    monkeypatch.setattr(_Request, "keyword", lambda *_: [1])
    monkeypatch.setattr(_Request, "vector", end if boundary == "vector" else lambda *_: [1])
    monkeypatch.setattr(_Request, "expand", end if boundary == "expand" else lambda *_: [])
    monkeypatch.setattr(_Request, "document", lambda *_: "sample")
    monkeypatch.setattr(_Request, "row", lambda *_: presented.append(1))
    with pytest.raises(InterruptedError):
        SearchService(FakeEmbedding(), reranker=Reranker()).search(store.writer, "예산", check_cancel=check)
    assert presented == []
