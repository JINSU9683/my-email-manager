from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from core.test_llm import Recorder
from mailmgr.app.config import Settings
from mailmgr.app.search_runtime import SearchRuntime
from mailmgr.app.server import create_app
from mailmgr.core.llm import DataClass, LlmGateway, LlmResult, load_endpoint, save_endpoint
from mailmgr.core.store import Store
from mailmgr.features.search.query import SearchService

from .conftest import FakeEmbedding, add_mail, indexer, run_index


def test_candidates_review_toggle_and_selected_evaluation(
    store: Store, eval_db: Store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with store.batch() as conn:
        add_mail(conn, 1, body="예산 승인 회의의 결정과 프로젝트 진행 상황을 알려 드립니다.")
        add_mail(conn, 2, state="excluded")
        add_mail(conn, 3, state="record_only")
    eval_db.writer.execute(
        "INSERT INTO search_eval_question VALUES('sample-a','예산','[1]','body','sample',1)"
    )
    embedding = FakeEmbedding()
    run_index(indexer(store, embedding)[0])
    service = SearchService(embedding)
    monkeypatch.setattr(SearchRuntime, "service", lambda self, conn: service)
    calls = []

    def invoke(self, conn, stage, messages, data_class):
        assert stage == "eval_question" and data_class == DataClass.COMPANY_MAIL
        mails = json.loads(messages[-1].content)
        assert [mail["mail_id"] for mail in mails] == [1]
        calls.append(stage)
        return LlmResult(
            json.dumps(
                {
                    "questions": [
                        {"question": "예산 승인 결과는?", "mail_id": 1, "type": "body"},
                        {"question": "제외된 메일", "mail_id": 2},
                        {"question": "없는 메일", "mail_id": 999},
                        {"question": "같은 메일 중복", "mail_id": 1},
                    ]
                }
            ),
            0,
            "fake",
            "ollama",
        )

    monkeypatch.setattr(LlmGateway, "invoke", invoke)
    app = create_app(Settings(data_dir=store.data_dir, web_dist=tmp_path / "none"))
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        made = client.post("/api/search/evaluation/candidates", json={"count": 20})
        assert made.status_code == 200, made.text
        candidate = made.json()["items"][0]
        assert len(made.json()["items"]) == 1
        assert client.get("/api/search/evaluation/questions?source=user").json()["items"] == []
        adopted = client.post("/api/search/evaluation/questions", json=candidate)
        assert adopted.status_code == 200
        qid = adopted.json()["id"]
        question = {**candidate, "question": "예산 승인 결정을 확인", "enabled": True}
        assert client.post(f"/api/search/evaluation/questions/{qid}", json=question).status_code == 200
        user = client.get("/api/search/evaluation/questions?source=user").json()["items"]
        assert user[0]["source"] == "user" and user[0]["question"] == question["question"]
        for source in ("sample", "user"):
            result = client.post(
                "/api/search/evaluation/run",
                json={
                    "source": source,
                    "mode": "keyword",
                    "rewrite": False,
                    "rerank": False,
                },
            )
            assert result.status_code == 200, result.text
            assert result.json()["count"] == 1 and result.json()["recall_at_10"] == 1
            assert result.json()["settings"]["source"] == source
        question["enabled"] = False
        assert client.post(f"/api/search/evaluation/questions/{qid}", json=question).status_code == 200
        disabled = client.get("/api/search/evaluation/questions?source=user").json()["items"][0]
        assert not disabled["enabled"]
        assert client.post("/api/search/evaluation/run", json={"source": "user"}).status_code == 422
        assert len(client.get("/api/search/evaluation/recent").json()["items"]) == 2
        assert client.post(f"/api/search/evaluation/questions/{qid}/delete", json={}).status_code == 200
        assert client.get("/api/search/evaluation/questions?source=user").json()["items"] == []
        assert client.post(f"/api/search/evaluation/questions/{qid}/delete", json={}).status_code == 404
        assert (
            client.post(
                "/api/search/evaluation/questions",
                json={
                    **candidate,
                    "answer_mail_ids": [999],
                },
            ).status_code
            == 422
        )
        assert client.post("/api/search/evaluation/candidates", json={"count": 21}).status_code == 422
    assert calls == ["eval_question"]


def test_candidates_use_only_search_indexed_mails(
    store: Store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = []
    monkeypatch.setattr(LlmGateway, "invoke", lambda *args, **kwargs: calls.append(True))
    with store.batch() as conn:
        add_mail(conn, 1)
    app = create_app(Settings(data_dir=store.data_dir, web_dist=tmp_path / "none"))
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        # 등재됐지만 색인 전이면 검색이 찾을 수 없으므로 정답 후보로 쓰지 않는다.
        response = client.post("/api/search/evaluation/candidates", json={})
        assert response.status_code == 422
        assert response.json()["detail"].startswith("색인 문제:")
    assert not calls

    run_index(indexer(store, FakeEmbedding())[0])
    with store.batch() as conn:
        add_mail(conn, 2)

    def invoke(self, conn, stage, messages, data_class):
        assert [mail["mail_id"] for mail in json.loads(messages[-1].content)] == [1]
        return LlmResult('{"questions":[]}', 0, "fake", "ollama")

    monkeypatch.setattr(LlmGateway, "invoke", invoke)
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        assert client.post("/api/search/evaluation/candidates", json={}).status_code == 200


def _set_eval_endpoint(app, client: TestClient, **changes: object) -> None:
    # 이벤트 루프 스레드가 가진 연결은 그 스레드에서만 변경한다.
    async def change() -> None:
        config = app.state.store.config
        save_endpoint(config, replace(load_endpoint(config, "ollama"), **changes))

    assert client.portal is not None
    client.portal.call(change)


def test_candidates_use_company_endpoint_allowed_for_company_mail(
    store: Store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """사내 API처럼 회사 메일이 허용된 원격 연결로도 후보를 만든다(2026-11-12 사용자 결정)."""
    with store.batch() as conn:
        add_mail(conn, 1)
    run_index(indexer(store, FakeEmbedding())[0])
    calls = []

    def invoke(self, conn, stage, messages, data_class):
        calls.append(data_class)
        return LlmResult('{"questions":[{"mail_id":1,"question":"질문"}]}', 0, "fake", "ollama")

    monkeypatch.setattr(LlmGateway, "invoke", invoke)
    app = create_app(Settings(data_dir=store.data_dir, web_dist=tmp_path / "none"))
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        _set_eval_endpoint(app, client, base_url="https://llm.company.invalid/v1")
        response = client.post("/api/search/evaluation/candidates", json={})
        assert response.status_code == 200
        assert response.json()["items"][0]["answer_mail_ids"] == [1]
    assert calls == [DataClass.COMPANY_MAIL]


def test_candidates_ignore_legacy_allowed_and_use_selected_endpoint(
    store: Store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with store.batch() as conn:
        add_mail(conn, 1)
    run_index(indexer(store, FakeEmbedding())[0])
    recorder = Recorder('{"questions":[{"mail_id":1,"question":"합성 질문"}]}')
    monkeypatch.setattr(LlmGateway, "_model", lambda self, ep, st: recorder(ep, st, None))
    app = create_app(Settings(data_dir=store.data_dir, web_dist=tmp_path / "none"))
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        _set_eval_endpoint(
            app, client, base_url="https://remote.invalid", allowed=frozenset({DataClass.PUBLIC})
        )
        response = client.post("/api/search/evaluation/candidates", json={})
        assert response.status_code == 200
        assert response.json()["items"][0]["answer_mail_ids"] == [1]
    assert len(recorder.calls) == 1
    assert recorder.calls[0][0].base_url == "https://remote.invalid"


def test_candidates_llm_failure_has_distinct_reason(
    store: Store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with store.batch() as conn:
        add_mail(conn, 1)
    run_index(indexer(store, FakeEmbedding())[0])

    def broken(*args, **kwargs):
        raise RuntimeError("mail secret from server")

    monkeypatch.setattr(LlmGateway, "invoke", broken)
    app = create_app(Settings(data_dir=store.data_dir, web_dist=tmp_path / "none"))
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        response = client.post("/api/search/evaluation/candidates", json={})
        assert response.status_code == 422
        assert response.json()["detail"].startswith("LLM 호출 문제:")
        assert "mail secret" not in response.text


@pytest.mark.parametrize("reply", ["mail secret", '{"questions":42}', '{"questions":[null]}'])
def test_invalid_candidates_do_not_persist(
    store: Store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reply: str
) -> None:
    with store.batch() as conn:
        add_mail(conn, 1)
    monkeypatch.setattr(LlmGateway, "invoke", lambda *args, **kwargs: LlmResult(reply, 0, "fake", "ollama"))
    app = create_app(Settings(data_dir=store.data_dir, web_dist=tmp_path / "none"))
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        response = client.post("/api/search/evaluation/candidates", json={})
        assert response.status_code in {200, 422}
        assert "mail secret" not in response.text
        assert client.get("/api/search/evaluation/questions").json()["items"] == []


def test_reranker_is_off_by_default_and_selectable(store: Store, tmp_path: Path) -> None:
    runtime = SearchRuntime(Settings(data_dir=store.data_dir))
    assert runtime.service(store.writer).reranker is None
    app = create_app(Settings(data_dir=store.data_dir, web_dist=tmp_path / "none"))
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        assert client.get("/api/search/settings").json()["reranker"] is None
        assert client.post("/api/search/settings", json={"reranker": "other/model"}).status_code == 422
        chosen = "nlpai-lab/KURE-Reranker-nano"
        assert client.post("/api/search/settings", json={"reranker": chosen}).status_code == 200
        assert client.get("/api/search/settings").json()["reranker"] == chosen
        assert client.post("/api/search/settings", json={"reranker": None}).status_code == 200
        assert client.get("/api/search/settings").json()["reranker"] is None
    with store.batch() as conn:
        conn.execute(
            "INSERT INTO setting(key,value) VALUES('search.reranker_model',?)", (json.dumps(chosen),)
        )
    service = runtime.service(store.writer)
    assert service.reranker is runtime.reranker and runtime.reranker.model_name == chosen
    assert runtime.configuration(store.writer)["reranker"] == chosen
