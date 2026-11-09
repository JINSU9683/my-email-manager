from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from mailmgr.app.config import Settings
from mailmgr.app.search_runtime import SearchRuntime
from mailmgr.app.server import create_app
from mailmgr.core.store import Store
from mailmgr.features.search.query import SearchService

from .conftest import FakeEmbedding, add_mail, indexer, run_index


def test_search_api_contract_and_security(
    store: Store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with store.batch() as conn:
        add_mail(conn, 1, body="예산 프로젝트 검토의 결과를 길게 공유하니 회신해 주세요.")
        conn.execute("INSERT INTO search_eval_question VALUES('a','예산','[1]','body','user',1)")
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
