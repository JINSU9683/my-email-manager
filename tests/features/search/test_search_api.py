from __future__ import annotations

import threading
import time
from dataclasses import replace
from itertools import count
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from mailmgr.app.config import Settings
from mailmgr.app.search_runtime import SearchRuntime
from mailmgr.app.server import create_app
from mailmgr.core.store import Store
from mailmgr.features.search.domain.query import TUNING
from mailmgr.features.search.query import SearchService

from .conftest import FakeEmbedding, add_mail, indexer, run_index


def test_index_embedding_does_not_hold_writer_lock(store: Store) -> None:
    class ConcurrentEmbedding(FakeEmbedding):
        def encode_documents(self, texts):
            other = Store(store.data_dir)
            try:
                other.writer.execute("PRAGMA busy_timeout=50")
                with other.batch() as conn:
                    conn.execute("INSERT OR REPLACE INTO setting VALUES('concurrent-index','true')")
            finally:
                other.close()
            return super().encode_documents(texts)

    with store.batch() as conn:
        add_mail(conn, 1)
    run_index(indexer(store, ConcurrentEmbedding())[0])
    assert (
        store.writer.execute("SELECT value FROM setting WHERE key='concurrent-index'").fetchone()[0] == "true"
    )


@pytest.mark.timing
def test_first_results_do_not_wait_for_rewrite(
    store: Store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    blocked = threading.Event()
    started_rewrite = threading.Event()

    def rewrite(*_: object) -> str:
        started_rewrite.set()
        assert blocked.wait(5)
        return '{"query":"예산","filters":{"people":["홍길동"]}}'

    with store.batch() as conn:
        add_mail(conn, 1, body="예산 프로젝트 검토 결과입니다.")
    fake = FakeEmbedding()
    run_index(indexer(store, fake)[0])
    service = SearchService(fake, rewrite_call=rewrite)
    monkeypatch.setattr(SearchRuntime, "service", lambda self, conn: service)
    # 준비된 시험 서비스의 첫 응답을 잰다.
    monkeypatch.setattr(SearchRuntime, "start_warmup", lambda self: None)
    app = create_app(Settings(data_dir=store.data_dir, web_dist=tmp_path / "none"))
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        started = time.monotonic()
        first = client.post("/api/search", json={"question": "예산"})
        assert time.monotonic() - started < 2
        assert first.json()["items"][0]["mail_id"] == 1
        assert not started_rewrite.is_set()
        blocked.set()
        enriched = client.post("/api/search/enrich", json={"question": "예산"})
        assert enriched.status_code == 200 and started_rewrite.is_set()
        assert enriched.json()["filters"]["people"] == ["홍길동"]


@pytest.mark.timing
def test_rewrite_timeout_does_not_remove_first_results(
    store: Store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = threading.Event()

    def rewrite(*_: object) -> str:
        release.wait(3)
        raise TimeoutError()

    with store.batch() as conn:
        add_mail(conn, 1)
    fake = FakeEmbedding()
    run_index(indexer(store, fake)[0])
    service = SearchService(
        fake,
        rewrite_call=rewrite,
        tuning=replace(TUNING, rewrite_timeout=0.02),
        rewrite_clock=count(step=0.02).__next__,
    )
    monkeypatch.setattr(SearchRuntime, "service", lambda self, conn: service)
    monkeypatch.setattr(SearchRuntime, "start_warmup", lambda self: None)
    with TestClient(
        create_app(Settings(data_dir=store.data_dir)), base_url="http://127.0.0.1:8765"
    ) as client:
        try:
            started = time.monotonic()
            first = client.post("/api/search", json={"question": "예산"}).json()
            assert time.monotonic() - started < 2 and first["items"]
            extra = client.post("/api/search/enrich", json={"question": "예산"}).json()
            assert extra["mail_ids"] == first["mail_ids"]
            assert "시간 초과" in extra["skipped"]["rewrite"]
        finally:
            release.set()


def test_search_api_ignores_mail_ids_filter(store: Store, tmp_path: Path, monkeypatch) -> None:
    with store.batch() as conn:
        for mail_id in (1, 2):
            add_mail(conn, mail_id, body="예산 프로젝트 검토 결과입니다.")
    fake = FakeEmbedding()
    run_index(indexer(store, fake)[0])
    service = SearchService(fake)
    monkeypatch.setattr(SearchRuntime, "service", lambda self, conn: service)
    monkeypatch.setattr(SearchRuntime, "start_warmup", lambda self: None)
    app = create_app(Settings(data_dir=store.data_dir, web_dist=tmp_path / "none"))
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        baseline = client.post("/api/search", json={"question": "예산"})
        filtered = client.post("/api/search", json={"question": "예산", "filters": {"mail_ids": [2]}})
    assert baseline.status_code == filtered.status_code == 200
    assert set(baseline.json()["mail_ids"]) == {1, 2}
    assert filtered.json()["mail_ids"] == baseline.json()["mail_ids"]


def test_search_api_contract_and_security(
    store: Store, eval_db: Store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with store.batch() as conn:
        add_mail(conn, 1, body="예산 프로젝트 검토의 결과를 길게 공유하니 회신해 주세요.")
    eval_db.writer.execute("INSERT INTO search_eval_question VALUES('a','예산','[1]','body','user',1)")
    fake = FakeEmbedding()
    run_index(indexer(store, fake)[0])
    service = SearchService(fake)
    monkeypatch.setattr(SearchRuntime, "service", lambda self, conn: service)
    app = create_app(Settings(data_dir=store.data_dir, web_dist=tmp_path / "none"))
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        response = client.post(
            "/api/search", json={"question": "예산", "previous_rewrite": {"query": "예산"}}
        )
        assert response.status_code == 200
        payload = response.json()
        assert payload["items"][0]["mail_id"] == 1
        assert {
            "items",
            "rewrite",
            "filters",
            "people",
            "skipped",
            "timings",
            "page",
            "has_more",
            "mail_ids",
        } <= payload.keys()
        body_only = client.post(
            "/api/search",
            json={"question": "예산", "previous_rewrite": {"query": "예산"}, "attachments": False},
        )
        assert body_only.status_code == 200 and body_only.json()["mail_ids"] == [1]
        assert client.post("/api/search", json={"question": "예산", "attachments": "x"}).status_code == 422
        assert client.post("/api/search", json={"question": " "}).status_code == 422
        assert client.post("/api/search", json={"question": "예산", "page": 0}).status_code == 422
        assert (
            client.post(
                "/api/search", headers={"Origin": "https://evil.test"}, json={"question": "예산"}
            ).status_code
            == 403
        )
        assert (
            client.post("/api/search", headers={"Host": "evil.test"}, json={"question": "예산"}).status_code
            == 400
        )
        result = client.post(
            "/api/search/evaluation/run", json={"mode": "keyword", "rewrite": False, "rerank": False}
        )
        assert result.status_code == 200 and result.json()["recall_at_10"] == 1
        assert client.get("/api/search/evaluation/recent").json()["items"][0]["id"] == result.json()["id"]


def test_rewrite_limit_follows_endpoint(store: Store) -> None:
    """2026-11-26 e2e: 외부 API 질의 변환이 8초 고정 상한에 매번 걸려 기간 필터가 빠졌다."""
    from mailmgr.core.llm import DataClass, Endpoint, EndpointKind, load_stage, save_endpoint, save_stage

    runtime = SearchRuntime(Settings(data_dir=store.data_dir))
    config = runtime.config
    try:
        assert runtime.rewrite_limit() == TUNING.rewrite_timeout
        save_endpoint(
            config,
            Endpoint("nvidia", EndpointKind.OPENAI, "https://example.invalid/v1", frozenset(DataClass)),
        )
        save_stage(config, replace(load_stage(config, "query_rewrite"), endpoint="nvidia", model="remote"))
        assert runtime.rewrite_limit() == 30
        save_stage(config, replace(load_stage(config, "query_rewrite"), timeout=45))
        assert runtime.rewrite_limit() == 45
        assert runtime.service(store.writer).tuning.rewrite_timeout == 45
    finally:
        runtime.close()
