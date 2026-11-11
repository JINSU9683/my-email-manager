"""묶음 D: 저장 전 연결 시험, 프롬프트 이력과 호출 시 데이터 경계."""

from dataclasses import replace
from datetime import date
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import HumanMessage

from core.test_llm import Recorder
from mailmgr.app.assembly import LOCAL_ENDPOINT, MIGRATIONS, open_store
from mailmgr.app.config import Settings
from mailmgr.app.server import create_app
from mailmgr.core.llm import (
    LlmBlockedError,
    LlmGateway,
    MemoryCredentialStore,
    load_stage,
    save_endpoint,
    save_stage,
)
from mailmgr.core.llm.config import DataClass
from mailmgr.core.store import Store
from mailmgr.features.interpretation.service import gateway_vision


def test_stage_edit_reset_history_and_execution_version(tmp_path: Path) -> None:
    app = create_app(Settings(data_dir=tmp_path, web_dist=tmp_path / "no-web"))
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        listing = client.get("/api/llm/stages")
        assert listing.status_code == 200
        stages = {row["stage"]: row for row in listing.json()["items"]}
        assert set(stages) == {
            "triage",
            "image_text",
            "image_summary",
            "attachment_description",
            "mail_interpretation",
            "query_rewrite",
            "eval_question",
        }
        assert all(row["system_prompt"] for row in stages.values())
        original = stages["image_text"]["system_prompt"]
        edited = client.put(
            "/api/llm/stages/image_text",
            json={
                "endpoint": "ollama",
                "model": "small-model",
                "system_prompt": "사용자 이미지 지시",
            },
        )
        assert edited.status_code == 200
        version = edited.json()["prompt_version"]
        assert version != stages["image_text"]["prompt_version"]
        # TestClient의 루프 소유 쓰기 연결 대신 별도 연결을 쓴다.
        store = open_store(tmp_path)
        try:
            recorder = Recorder("설명: 그림")
            gw = LlmGateway(MemoryCredentialStore(), tmp_path / "logs", recorder)
            with store.batch() as conn:
                result = gateway_vision(gw, conn, b"synthetic-image")
                run = conn.execute("SELECT * FROM ai_run WHERE id=?", (result.ai_run_id,)).fetchone()
                assert (run["model"], run["prompt_version"]) == ("small-model", version)
                assert recorder.sent[0][0].content == "사용자 이미지 지시"
                assert len(recorder.sent[0]) == 2
        finally:
            store.close()
        reset = client.post("/api/llm/stages/image_text/reset")
        assert reset.status_code == 200 and reset.json()["system_prompt"] == original
        assert reset.json()["prompt_version"] != version
        history = client.get("/api/llm/stages/image_text/history").json()["items"]
        assert [h["action"] for h in history] == ["reset", "update"]
        assert history[1]["before"]["system_prompt"] == original
        assert client.put("/api/llm/stages/image_text", json={"endpoint": "missing"}).status_code == 400


def test_draft_connection_test_does_not_save_and_redacts_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import mailmgr.app.build.api as api

    recorder = Recorder("pong test-secret")
    credentials = MemoryCredentialStore()
    monkeypatch.setattr(api, "WindowsCredentialStore", lambda: credentials)
    monkeypatch.setattr(api, "gateway", lambda _: LlmGateway(credentials, tmp_path / "logs", recorder))
    app = create_app(Settings(data_dir=tmp_path, web_dist=tmp_path / "no-web"))
    draft = {
        "name": "trial",
        "kind": "openai",
        "base_url": "http://127.0.0.1:9999/v1",
        "allowed": ["public"],
        "api_key": "test-secret",
        "model": "tiny",
    }
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        result = client.post("/api/llm/endpoints/test", json=draft)
        assert result.status_code == 200
        assert result.json()["ok"] and result.json()["seconds"] >= 0
        assert "pong" in result.json()["detail"] and "test-secret" not in result.text
        assert recorder.calls[-1][1].model == "tiny"
        assert client.get("/api/llm/endpoints/trial/key").status_code == 404
        assert client.post("/api/llm/endpoints", json=draft).status_code == 200
        assert client.get("/api/llm/endpoints/trial/key").json() == {"api_key": "test-secret"}
        assert (
            client.put(
                "/api/llm/stages/image_summary", json={"endpoint": "trial", "model": "tiny"}
            ).status_code
            == 200
        )
        store = open_store(tmp_path)
        try:
            gw = LlmGateway(credentials, tmp_path / "logs", recorder)
            calls = len(recorder.calls)
            with pytest.raises(LlmBlockedError), store.batch() as conn:
                gw.invoke(conn, "image_summary", [HumanMessage("회사 자료")], DataClass.COMPANY_MAIL)
            assert len(recorder.calls) == calls
            assert "company_mail" in (tmp_path / "logs/llm-blocked.jsonl").read_text()
            assert load_stage(store.writer, "image_summary").endpoint == "trial"
        finally:
            store.close()


def test_codex_draft_is_public_only_and_reports_test_support(tmp_path: Path) -> None:
    with TestClient(create_app(Settings(data_dir=tmp_path)), base_url="http://127.0.0.1:8765") as client:
        draft = {
            "name": "codex",
            "kind": "codex_exec",
            "base_url": "codex",
            "allowed": ["public", "company_mail"],
        }
        assert client.post("/api/llm/endpoints", json=draft).status_code == 400
        draft["allowed"] = ["public"]
        assert client.post("/api/llm/endpoints", json=draft).status_code == 200
        ep = next(ep for ep in client.get("/api/llm/endpoints").json()["items"] if ep["name"] == "codex")
        assert ep["test_supported"] is True


def test_legacy_prompt_migration_preserves_edits_and_runs_once(tmp_path: Path) -> None:
    store = Store(tmp_path)
    store.migrate(
        [
            m
            for m in MIGRATIONS
            if not (
                (m.namespace == "core.llm" and m.version >= 5)
                or (m.namespace == "interpretation" and m.version >= 3)
            )
        ]
    )
    with store.batch() as conn:
        save_endpoint(conn, LOCAL_ENDPOINT)
        conn.execute(
            "INSERT INTO llm_stage(stage,endpoint,model,system_prompt,prompt_version)"
            " VALUES('triage','ollama','custom-model','custom prompt','custom-version')"
        )
        conn.execute("INSERT INTO llm_stage(stage,endpoint,model) VALUES('image_text','ollama','vision')")
    store.close()
    store = open_store(tmp_path)
    try:
        original = load_stage(store.writer, "triage")
        assert (original.model, original.system_prompt, original.prompt_version) == (
            "custom-model",
            "custom prompt",
            "custom-version",
        )
        assert load_stage(store.writer, "image_text").system_prompt
        assert load_stage(store.writer, "image_summary").model == "gemma4:e4b"
        assert load_stage(store.writer, "mail_interpretation").retry_prompt
        assert store.migrate(MIGRATIONS) == []
        store.writer.execute("UPDATE llm_stage SET system_prompt=NULL WHERE stage='image_text'")
    finally:
        store.close()
    store = open_store(tmp_path)
    try:
        assert load_stage(store.writer, "image_text").system_prompt is None
    finally:
        store.close()


def test_saved_connection_error_reports_elapsed_without_exposing_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import mailmgr.app.build.api as api

    class UnreadableCredentials(MemoryCredentialStore):
        def get(self, name: str) -> str | None:
            raise RuntimeError("credentials unavailable")

    credentials = UnreadableCredentials()
    monkeypatch.setattr(api, "WindowsCredentialStore", lambda: credentials)
    monkeypatch.setattr(api, "gateway", lambda _: LlmGateway(credentials, tmp_path / "logs", Recorder()))
    with TestClient(create_app(Settings(data_dir=tmp_path)), base_url="http://127.0.0.1:8765") as client:
        assert (
            client.post(
                "/api/llm/endpoints",
                json={
                    "name": "broken",
                    "kind": "openai",
                    "base_url": "http://127.0.0.1:9999/v1",
                    "api_key": "secret",
                },
            ).status_code
            == 200
        )
        result = client.post("/api/llm/endpoints/broken/test", json={"model": "fake"})
        assert result.status_code == 200
        assert not result.json()["ok"] and result.json()["seconds"] >= 0
        assert result.json()["detail"] and "secret" not in result.text


def test_query_rewrite_uses_database_prompt_and_separate_date(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import mailmgr.app.search_runtime as runtime_module

    store = open_store(tmp_path)
    try:
        with store.batch() as conn:
            save_endpoint(conn, replace(LOCAL_ENDPOINT, name="fake-local"))
            save_stage(
                conn,
                replace(
                    load_stage(conn, "query_rewrite"),
                    endpoint="fake-local",
                    system_prompt="custom query instruction",
                    prompt_version="custom-query",
                ),
            )
        recorder = Recorder('{"query":"measurement","variants":[],"filters":{}}')
        gateway = LlmGateway(MemoryCredentialStore(), tmp_path / "logs", recorder)
        monkeypatch.setattr(runtime_module, "LlmGateway", lambda *_: gateway)
        runtime = runtime_module.SearchRuntime(Settings(data_dir=tmp_path))
        assert runtime.rewrite("측정", date(2026, 11, 12))
        assert recorder.sent[0][0].content == "custom query instruction"
        assert "2026-11-12" in recorder.sent[0][1].content
        assert recorder.sent[0][-1].content == "측정"
        assert store.writer.execute("SELECT prompt_version FROM ai_run").fetchone()[0] == "custom-query"
    finally:
        store.close()
