"""모델 프로세스의 포트 교체와 준비 전 검색은 로컬 가짜로 검증한다."""

from collections.abc import Sequence
from pathlib import Path
from time import perf_counter

import pytest
from fastapi.testclient import TestClient

from mailmgr.app.config import Settings
from mailmgr.app.model_host import ModelHost, ModelProcessLost, RemoteEmbedding, RemoteTokenizer
from mailmgr.app.search_runtime import SearchRuntime
from mailmgr.app.server import create_app
from mailmgr.core.embedding import EmbeddingNotReady
from mailmgr.core.store import Store
from mailmgr.features.search.adapters.kiwi import default_tokenizer, use_tokenizer
from mailmgr.features.search.adapters.tokens import model_counter, use_model_counter
from mailmgr.features.search.domain.rules import TokenCounter
from mailmgr.features.search.query import SearchService
from model_host_support import SlowKiwiBackend

from .conftest import FakeEmbedding, add_attachment, add_mail, indexer, run_index


@pytest.mark.parametrize("ready_wait,keyword_only", [(2.0, True), (15.0, False)])
def test_ready_wait_extends_semantic_wait(
    store: Store, monkeypatch: pytest.MonkeyPatch, ready_wait: float, keyword_only: bool
) -> None:
    from mailmgr.core.embedding import readiness

    with store.batch() as conn:
        add_mail(conn, 1, body="프로젝트 예산 검토 결과와 일정을 확인하고 의견을 보내 주세요.")
    run_index(indexer(store, FakeEmbedding())[0])
    now = [100.0]
    monkeypatch.setattr(readiness, "monotonic", lambda: now[0])

    class SlowEmbedding(FakeEmbedding):
        def encode_query(self, text: str) -> list[float]:
            if readiness.query_readiness_remaining() < 5:
                raise EmbeddingNotReady()
            now[0] += 5
            return super().encode_query(text)

    result = SearchService(SlowEmbedding()).search(
        store.writer, "예산", rewrite=False, rerank=False, ready_wait=ready_wait
    )
    assert bool(result["skipped"].get("vector")) is keyword_only
    assert result["mail_ids"] == [1]


def test_search_tab_wait_unchanged(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    from mailmgr.core.embedding import readiness

    with store.batch() as conn:
        add_mail(conn, 1, body="프로젝트 예산 검토 결과와 일정을 확인하고 의견을 보내 주세요.")
    run_index(indexer(store, FakeEmbedding())[0])
    monkeypatch.setattr(readiness, "monotonic", lambda: 100.0)
    waits = []

    class WarmingEmbedding(FakeEmbedding):
        def encode_query(self, text: str) -> list[float]:
            waits.append(readiness.query_readiness_remaining())
            raise EmbeddingNotReady()

    result = SearchService(WarmingEmbedding()).search(store.writer, "예산", rewrite=False)
    assert result["skipped"]["vector"] and waits == [2.0]


@pytest.mark.slow
@pytest.mark.timing
@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("mode", ["hybrid", "vector"])
def test_slow_kiwi_and_embedding_share_search_readiness_budget(
    store: Store, tmp_path: Path, restart: bool, mode: str
) -> None:
    with store.batch() as conn:
        add_mail(conn, 1, body="budget review project schedule")
        add_attachment(conn, 1)
    run_index(indexer(store, FakeEmbedding())[0])
    host = ModelHost(tmp_path / "model", factory=SlowKiwiBackend)
    try:
        if restart:
            host.call("echo", "started")
            with pytest.raises(ModelProcessLost):
                host.call("crash")
        service = SearchService(RemoteEmbedding(host), tokenizer=RemoteTokenizer(host))
        started = perf_counter()
        result = service.search(store.writer, "budget", mode=mode, rewrite=False, rerank=False)
        seconds = perf_counter() - started
        print(f"restart={restart} mode={mode} search_seconds={seconds:.4f}")
        assert result["mail_ids"] == [1]
        assert "vector" in result["skipped"]
        assert "budget" in result["items"][0]["preview"]["text"].casefold()
        assert result["items"][0]["location"] is None
        assert result["items"][0]["attachments"] == ["일정.txt"]
        assert seconds < 3
        assert host.wait_query(10), host.status()
        started = perf_counter()
        result = service.search(store.writer, "budget", mode=mode, rewrite=False, rerank=False)
        assert "vector" not in result["skipped"]
        assert result["items"][0]["semantic_rank"] == 1
        assert perf_counter() - started < 1
    finally:
        host.close()


class FakeTokenizer:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def __call__(self, text: str) -> str:
        self.calls.append(("words", text))
        return "injectedtoken"

    def analyze(self, text: str, *, attachment: bool = False) -> list[tuple[str, str]]:
        self.calls.append(("analyze", text))
        return [("injectedtoken", "NNG")]

    def gram_phrases(self, text: str, columns: Sequence[str] = ()) -> list[str]:
        self.calls.append(("grams", text))
        return []

    def file_keyword_tokens(self, text: str, description: str, count: TokenCounter) -> list[tuple[str, str]]:
        self.calls.append(("file", text))
        return [("injectedfile", "NNG")]

    def file_keywords(self, text: str, description: str, count: TokenCounter) -> str:
        return "injectedfile"

    def preload(self) -> None:
        self.calls.append(("preload", ""))


def test_preview_counter_uses_registered_callback_without_loading_transformers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import builtins

    original_import = builtins.__import__

    def guarded_import(name, *args, **kwargs):
        if name == "transformers":
            raise AssertionError("서버에서 transformers를 불렀다")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", guarded_import)
    seen = []

    def factory(model):
        seen.append(model)
        return lambda text: len(text.split())

    previous = use_model_counter(factory)
    try:
        assert model_counter("fake")("one two three") == 3
        assert model_counter("fake")("one") == 1
        assert seen == ["fake"]
        use_model_counter(lambda model: lambda text: 7)
        assert model_counter("fake")("one") == 7
    finally:
        use_model_counter(previous)


def test_index_plan_uses_optional_batch_methods(store: Store) -> None:
    class BatchEmbedding(FakeEmbedding):
        def __init__(self):
            super().__init__()
            self.batches: list[list[str]] = []

        def count_tokens_batch(self, texts):
            self.batches.append(list(texts))
            return [self.count_tokens(text) for text in texts]

    class BatchTokenizer(FakeTokenizer):
        def __init__(self):
            super().__init__()
            self.batches: list[list[str]] = []

        def analyze_batch(self, texts):
            self.batches.append(list(texts))
            return [self.analyze(text) for text in texts]

    previous = default_tokenizer()
    tokenizer, embedding = BatchTokenizer(), BatchEmbedding()
    try:
        use_tokenizer(tokenizer)
        with store.batch() as conn:
            add_mail(conn, 1, body="첫 번째 메일의 예산 검토 결과를 길게 공유합니다.")
            add_mail(conn, 2, body="두 번째 메일의 프로젝트 일정 조정 결과를 공유합니다.")
        run_index(indexer(store, embedding)[0])
        assert embedding.batches and tokenizer.batches
        assert any("프로젝트 1" in batch and "프로젝트 2" in batch for batch in tokenizer.batches)
        assert len(embedding.batches[0]) >= 2
        before = len(tokenizer.batches), len(embedding.batches)
        run_index(indexer(store, embedding)[0])
        assert (len(tokenizer.batches), len(embedding.batches)) == before
    finally:
        use_tokenizer(previous)


def test_replaced_default_tokenizer_is_used_by_index_and_search(store: Store) -> None:
    previous = default_tokenizer()
    fake = FakeTokenizer()
    try:
        use_tokenizer(fake)
        assert default_tokenizer() is fake
        with store.batch() as conn:
            add_mail(conn, 1)
            add_attachment(conn, 1)
        embedding = FakeEmbedding()
        run_index(indexer(store, embedding)[0])
        assert any(kind == "file" for kind, _ in fake.calls)
        assert any(kind == "analyze" for kind, _ in fake.calls)
        fake.calls.clear()
        result = SearchService(embedding).search(store.writer, "unrelated", mode="keyword", rewrite=False)
        assert result["mail_ids"] == [1]
        assert ("words", "unrelated") in fake.calls and ("grams", "unrelated") in fake.calls
    finally:
        use_tokenizer(previous)


@pytest.mark.parametrize("ready_queries", [0, 1])
@pytest.mark.parametrize("mode", ["hybrid", "vector"])
def test_primary_and_variant_not_ready_return_only_keyword_results(
    store: Store, ready_queries: int, mode: str
) -> None:
    with store.batch() as conn:
        add_mail(conn, 1, body="예산 검토 결과입니다.")
        add_mail(conn, 2, body="Budget review was approved.")
    run_index(indexer(store, FakeEmbedding())[0])

    class WarmingEmbedding(FakeEmbedding):
        queries = 0

        def encode_query(self, text: str) -> list[float]:
            self.queries += 1
            if self.queries > ready_queries:
                raise EmbeddingNotReady()
            return super().encode_query(text)

    embedding = WarmingEmbedding()
    result = SearchService(embedding).search(
        store.writer,
        "예산",
        previous_rewrite={"query": "예산", "variants": ["budget", "review"]},
        mode=mode,
        rerank=False,
    )
    assert set(result["mail_ids"]) == {1, 2}
    assert result["skipped"]["vector"] == "의미 검색 준비 중이라 키워드 결과만 보였습니다"
    assert all(item["semantic_rank"] is None for item in result["items"])
    assert embedding.queries == ready_queries + 1


def test_search_api_returns_keywords_and_notification_before_embedding_ready(
    store: Store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with store.batch() as conn:
        add_mail(conn, 1, body="예산 검토 결과와 프로젝트 일정을 길게 공유하니 의견을 보내 주세요.")
    run_index(indexer(store, FakeEmbedding())[0])

    class WarmingEmbedding(FakeEmbedding):
        def encode_query(self, text: str) -> list[float]:
            raise EmbeddingNotReady()

    service = SearchService(WarmingEmbedding())
    monkeypatch.setattr(SearchRuntime, "service", lambda self, conn: service)
    with TestClient(
        create_app(Settings(data_dir=store.data_dir, web_dist=tmp_path / "none")),
        base_url="http://127.0.0.1:8765",
    ) as client:
        for endpoint in ("/api/search", "/api/search/enrich"):
            response = client.post(endpoint, json={"question": "예산"})
            assert response.status_code == 200
            assert response.json()["mail_ids"] == [1]
            assert response.json()["skipped"]["vector"] == "의미 검색 준비 중이라 키워드 결과만 보였습니다"
