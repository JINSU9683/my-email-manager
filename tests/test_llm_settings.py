"""묶음 D: 저장 전 연결 시험, 프롬프트 이력과 호출 시 데이터 경계."""

import json
from dataclasses import replace
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import HumanMessage

from core.test_llm import Recorder
from mailmgr.app.assembly import LOCAL_ENDPOINT, MIGRATIONS, open_store
from mailmgr.app.config import Settings
from mailmgr.app.server import create_app
from mailmgr.core.config import default_config_store
from mailmgr.core.llm import (
    LlmGateway,
    MemoryCredentialStore,
    list_models,
    load_stage,
    save_endpoint,
    save_stage,
)
from mailmgr.core.llm.config import DataClass, Endpoint, EndpointKind
from mailmgr.core.llm.prompts import prompt_version
from mailmgr.core.store import Store
from mailmgr.features.interpretation.service import VISION_STAGE, vision_messages


def test_removed_digest_stage_row_is_hidden_and_left_in_the_file(tmp_path: Path) -> None:
    # 2026-11-29 사용자 결정: digest_period와 그 단계 qa_digest_rank를 없앴다. 예전 설정 파일에 남은 행은
    # 지우지 않고(사용자 파일을 앱이 임의로 고치지 않는다) 단계 목록에서만 숨긴다.
    config = default_config_store()
    saved = "llm:\n  stages:\n    qa_digest_rank:\n      endpoint: nvidia\n      model: x\n"
    config.path("settings.yaml").parent.mkdir(parents=True, exist_ok=True)
    config.path("settings.yaml").write_text(saved, encoding="utf-8")
    app = create_app(Settings(data_dir=tmp_path, web_dist=tmp_path / "no-web"))
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        listing = client.get("/api/llm/stages")
        assert listing.status_code == 200
        assert "qa_digest_rank" not in {row["stage"] for row in listing.json()["items"]}
    assert config.path("settings.yaml").read_text(encoding="utf-8") == saved


def test_retry_thinking_is_package_owned_and_thinking_budget_roundtrips(tmp_path: Path) -> None:
    # 재시도 생각 모드는 패키지가 정한다(첨부 설계 "외부 API의 생각 모드"). 생각 한도는 단계마다 저장한다.
    app = create_app(Settings(data_dir=tmp_path, web_dist=tmp_path / "no-web"))
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        stages = {s["stage"]: s for s in client.get("/api/llm/stages").json()["items"]}
        assert stages["thread_card"]["retry_thinking"] is True
        assert stages["thread_card"]["thinking_budget"] is None
        response = client.put(
            "/api/llm/stages/thread_card", json={"retry_thinking": False, "thinking_budget": 3072}
        )
        assert response.status_code == 200
        assert (response.json()["retry_thinking"], response.json()["thinking_budget"]) == (True, 3072)
        config = default_config_store()
        assert config.get("llm.stages.thread_card.thinking_budget") == 3072
        assert "retry_thinking" not in config.get("llm.stages.thread_card")
        cleared = client.put("/api/llm/stages/thread_card", json={"thinking_budget": None})
        assert cleared.json()["thinking_budget"] is None
        for bad in (64, 200000, "x"):
            assert client.put("/api/llm/stages/thread_card", json={"thinking_budget": bad}).status_code == 422


NVIDIA = Endpoint("nvidia", EndpointKind.OPENAI, "https://integrate.api.nvidia.com/v1")


def _set_main(config: Any, **values: Any) -> None:
    config.update_yaml(
        "settings.yaml",
        lambda doc: (
            doc.setdefault("llm", {}).setdefault("stages", {}).setdefault("qa_main", {}).update(values)
        ),
    )


def _tokens(stage: Any) -> tuple[Any, ...]:
    if isinstance(stage, dict):
        return stage["max_tokens"], stage["num_ctx"], stage["thinking"]
    return stage.max_tokens, stage.num_ctx, stage.thinking


def test_remote_main_stage_defaults_follow_connection(tmp_path: Path) -> None:
    # 2026-11-30 사용자 결정: 원격 연결의 메인 에이전트 기본값은 측정 기준선(v1.2.0-bl1130)과 같은
    # 출력 8,192·문맥 65,536·생각 켬. 로컬 Ollama 기본값은 8GB GPU·모델 재적재 때문에 그대로 둔다.
    config = default_config_store()
    save_endpoint(config, NVIDIA)
    assert _tokens(load_stage(config, "qa_main")) == (2048, 32768, False)
    _set_main(config, endpoint="nvidia", model="nvidia/synthetic")
    assert _tokens(load_stage(config, "qa_main")) == (8192, 65536, True)
    # 서브 에이전트는 원격 연결이어도 기본값 그대로다.
    config.update_yaml(
        "settings.yaml",
        lambda doc: doc["llm"]["stages"].setdefault("qa_verify", {}).update(endpoint="nvidia", model="m"),
    )
    assert _tokens(load_stage(config, "qa_verify")) == (1024, 32768, False)
    # 사용자가 적은 값이 기본값보다 앞선다.
    _set_main(config, max_tokens=4096, thinking=False)
    assert _tokens(load_stage(config, "qa_main")) == (4096, 65536, False)


def test_main_model_switch_follows_connection_defaults_and_thinking_toggle(tmp_path: Path) -> None:
    config = default_config_store()
    save_endpoint(config, NVIDIA)
    app = create_app(Settings(data_dir=tmp_path, web_dist=tmp_path / "no-web"))
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        remote = client.put("/api/llm/stages/qa_main", json={"endpoint": "nvidia", "model": "m"})
        assert _tokens(remote.json()) == (8192, 65536, True)
        local = client.put("/api/llm/stages/qa_main", json={"endpoint": "ollama", "model": "gemma4:e4b"})
        assert _tokens(local.json()) == (2048, 32768, False)
        # 직접 고친 값은 연결을 바꿔도 남는다.
        client.put("/api/llm/stages/qa_main", json={"max_tokens": 4096})
        mixed = client.put("/api/llm/stages/qa_main", json={"endpoint": "nvidia", "model": "m"})
        assert _tokens(mixed.json()) == (4096, 65536, True)
        # 생각 켜기·끄기·모델 기본값(비움)을 단계 편집에서 저장한다.
        for value in (False, None, True):
            saved = client.put("/api/llm/stages/qa_main", json={"thinking": value})
            assert saved.status_code == 200 and saved.json()["thinking"] is value
        assert client.put("/api/llm/stages/qa_main", json={"thinking": "x"}).status_code == 422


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
            "thread_card",
            "thread_card_detail",
            "signature_fields",
            "query_rewrite",
            "eval_question",
            "qa_eval_judge",
            "qa_eval_judge_external",
            "qa_eval_judge_backup",
            "qa_image",
            "qa_main",
            "qa_semantic_search",
            "qa_explore",
            "qa_verify",
            "qa_inquiry",
            "qa_compact",
            "qa_coverage",
            "qa_route",
        }
        assert all(row["system_prompt"] for row in stages.values())
        from mailmgr.app.build.api import STAGE_LABELS

        assert STAGE_LABELS["thread_card"] == "스레드 카드"
        assert STAGE_LABELS["thread_card_detail"] == "스레드 카드 상세"
        detail_stage = stages["thread_card_detail"]
        assert detail_stage["max_tokens"] == 1024 and detail_stage["response_format"] is None
        assert detail_stage["prompt_path"].endswith("thread_card_detail.md")
        agent = {
            "qa_main",
            "qa_semantic_search",
            "qa_explore",
            "qa_verify",
            "qa_inquiry",
            "qa_compact",
            "qa_coverage",
            "qa_route",
        }
        assert all(row["group"] == ("agent" if name in agent else "general") for name, row in stages.items())
        # 답변 판정(기본·대체)은 평가용 일반 단계다.
        # 에이전트 묶음은 여덟 단계다(2026-11-29 qa_digest_rank 삭제, 2026-12-02 qa_route 추가).
        judge = stages["qa_eval_judge"]
        assert judge["group"] == "general" and sum(r["group"] == "agent" for r in stages.values()) == 8
        assert (judge["endpoint"], judge["model"], judge["max_tokens"], judge["num_ctx"]) == (
            "ollama",
            "gemma4:e4b",
            512,
            32768,
        )
        external, backup = stages["qa_eval_judge_external"], stages["qa_eval_judge_backup"]
        assert external["group"] == backup["group"] == "general"
        assert (external["endpoint"], external["model"]) == ("codex", "gpt-6-luna")
        assert (backup["endpoint"], backup["model"]) == ("claude-code", "claude-haiku-5-5")
        # 이미지에 묻기는 이미지 모델을 쓰는 일반 단계다. 응답은 글이다.
        image = stages["qa_image"]
        assert image["group"] == "general"
        assert (image["endpoint"], image["model"], image["max_tokens"], image["num_ctx"]) == (
            "ollama",
            "qwen3-vl:8b-instruct",
            1024,
            8192,
        )
        assert stages["qa_main"]["tool_mode"] == "native"
        assert client.put("/api/llm/stages/qa_main", json={"tool_mode": "json"}).json()["tool_mode"] == "json"
        assert client.put("/api/llm/stages/qa_main", json={"tool_mode": "bad"}).status_code == 422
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
                result = gw.invoke(
                    conn, VISION_STAGE, vision_messages(b"synthetic-image"), DataClass.COMPANY_MAIL
                )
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
        assert {h["after"]["system_prompt"] for h in history} == {original, "사용자 이미지 지시"}
        assert any(h["is_default"] for h in history)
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
            with store.batch() as conn:
                result = gw.invoke(conn, "image_summary", [HumanMessage("합성 자료")], DataClass.COMPANY_MAIL)
            assert result.status == "done" and len(recorder.calls) == calls + 1
            assert not (tmp_path / "logs/llm-blocked.jsonl").exists()
            assert load_stage(default_config_store(), "image_summary").endpoint == "trial"
        finally:
            store.close()


def test_gemini_connection_save_discover_and_stage_selection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import mailmgr.app.build.api as api

    credentials = MemoryCredentialStore()
    recorder = Recorder("pong")
    monkeypatch.setattr(api, "WindowsCredentialStore", lambda: credentials)
    monkeypatch.setattr(
        api,
        "gateway",
        lambda _: LlmGateway(credentials, tmp_path / "logs", recorder, lambda ep, key: ["gemini-test"]),
    )
    draft = dict(
        name="gemini",
        kind="gemini",
        base_url="https://generativelanguage.googleapis.com/v1beta/openai",
        allowed=["public"],
        api_key="synthetic-gemini-key",
        models=["gemini-test"],
    )
    with TestClient(create_app(Settings(data_dir=tmp_path)), base_url="http://127.0.0.1:8765") as client:
        legacy = {**draft, "allowed": ["public", "company_mail"]}
        assert client.post("/api/llm/endpoints", json=legacy).status_code == 200
        listing = client.post("/api/llm/endpoints/discover", json=draft)
        assert listing.status_code == 200, listing.text
        assert listing.json()["models"] == ["gemini-test"]
        result = client.post("/api/llm/endpoints/test", json={**draft, "model": "gemini-test"})
        assert result.status_code == 200 and result.json()["ok"]
        assert client.post("/api/llm/endpoints", json=draft).status_code == 200
        assert client.get("/api/llm/endpoints/gemini/key").json()["api_key"] == draft["api_key"]
        assert (
            client.put(
                "/api/llm/stages/image_summary", json={"endpoint": "gemini", "model": "gemini-test"}
            ).status_code
            == 200
        )
        assert load_stage(default_config_store(), "image_summary").endpoint == "gemini"
        assert "synthetic-gemini-key" not in default_config_store().path("settings.yaml").read_text(
            encoding="utf-8"
        )


def test_codex_draft_ignores_legacy_allowed_and_reports_test_support(tmp_path: Path) -> None:
    with TestClient(create_app(Settings(data_dir=tmp_path)), base_url="http://127.0.0.1:8765") as client:
        draft = {
            "name": "codex",
            "kind": "codex_exec",
            "base_url": "codex",
            "allowed": ["public", "company_mail"],
        }
        assert client.post("/api/llm/endpoints", json=draft).status_code == 200
        draft["allowed"] = ["public"]
        assert client.post("/api/llm/endpoints", json=draft).status_code == 200
        ep = next(ep for ep in client.get("/api/llm/endpoints").json()["items"] if ep["name"] == "codex")
        assert ep["test_supported"] is True
        assert "allowed" not in ep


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
        conn.execute(
            "INSERT INTO llm_endpoint VALUES('ollama','openai','http://127.0.0.1:11434','[\"public\",\"company_mail\"]',NULL)"
        )
        conn.execute(
            "INSERT INTO llm_stage(stage,endpoint,model,system_prompt,prompt_version)"
            " VALUES('triage','ollama','custom-model','custom prompt','custom-version')"
        )
        conn.execute("INSERT INTO llm_stage(stage,endpoint,model) VALUES('image_text','ollama','vision')")
    store.close()
    store = open_store(tmp_path)
    try:
        original = load_stage(default_config_store(), "triage")
        assert (original.model, original.system_prompt, original.prompt_version) == (
            "custom-model",
            "custom prompt",
            prompt_version("custom prompt", None),
        )
        assert load_stage(default_config_store(), "image_text").system_prompt
        assert load_stage(default_config_store(), "image_summary").model == "gemma4:e4b"
        assert load_stage(default_config_store(), "mail_interpretation").retry_prompt
        # 이전 판에서 쓰던 모델과 기본 모델이 모두 모델 목록(템플릿)에 남는다.
        listed = {(m.endpoint, m.model) for m in list_models(default_config_store())}
        assert {("ollama", "custom-model"), ("ollama", "vision"), ("ollama", "gemma4:e4b")} <= listed
        assert store.migrate(MIGRATIONS) == []
        store.writer.execute("UPDATE llm_stage SET system_prompt=NULL WHERE stage='image_text'")
    finally:
        store.close()
    store = open_store(tmp_path)
    try:
        assert load_stage(default_config_store(), "image_text").system_prompt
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


@pytest.mark.parametrize(
    ("question", "last_week"),
    [("측정", False), ("지난주 측정", True), ("last week measurement", True)],
)
def test_query_rewrite_uses_database_prompt_and_question_specific_date(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, question: str, last_week: bool
) -> None:
    import mailmgr.app.search_runtime as runtime_module

    store = open_store(tmp_path)
    try:
        with store.batch():
            save_endpoint(default_config_store(), replace(LOCAL_ENDPOINT, name="fake-local"))
            save_stage(
                default_config_store(),
                replace(
                    load_stage(default_config_store(), "query_rewrite"),
                    endpoint="fake-local",
                    system_prompt="custom query instruction",
                    prompt_version="custom-query",
                ),
            )
        recorder = Recorder('{"query":"measurement","variants":[],"filters":{}}')
        gateway = LlmGateway(MemoryCredentialStore(), tmp_path / "logs", recorder)
        monkeypatch.setattr(runtime_module, "LlmGateway", lambda *_, **__: gateway)
        runtime = runtime_module.SearchRuntime(Settings(data_dir=tmp_path))
        assert runtime.rewrite(question, date(2026, 11, 12))
        assert recorder.sent[0][0].content == "custom query instruction"
        assert "2026-11-12" in recorder.sent[0][1].content
        assert ("2026-11-02~2026-11-08" in recorder.sent[0][1].content) is last_week
        assert ("지난주" in recorder.sent[0][1].content) is last_week
        assert recorder.sent[0][-1].content == question
        assert store.writer.execute("SELECT prompt_version FROM ai_run").fetchone()[0] == prompt_version(
            "custom query instruction", None
        )
    finally:
        store.close()


def test_model_list_seeds_defaults_adds_and_protects_used_entries(tmp_path: Path) -> None:
    with TestClient(create_app(Settings(data_dir=tmp_path)), base_url="http://127.0.0.1:8765") as client:
        items = {(m["endpoint"], m["model"]): m for m in client.get("/api/llm/models").json()["items"]}
        assert {("ollama", "gemma4:e4b"), ("ollama", "qwen3-vl:8b-instruct")} <= set(items)
        assert "image_text" in items[("ollama", "qwen3-vl:8b-instruct")]["used_by"]
        assert "company_mail" not in items[("ollama", "gemma4:e4b")]

        added = client.post("/api/llm/models", json={"endpoint": "ollama", "model": " tiny-fake "})
        assert added.status_code == 200 and added.json()["model"] == "tiny-fake"
        again = client.post("/api/llm/models", json={"endpoint": "ollama", "model": "tiny-fake"})
        assert again.json()["id"] == added.json()["id"]
        missing = client.post("/api/llm/models", json={"endpoint": "missing", "model": "x"})
        assert missing.status_code == 400 and missing.json()["detail"] == "등록된 연결을 선택하세요"

        used = items[("ollama", "qwen3-vl:8b-instruct")]["id"]
        refused = client.delete(f"/api/llm/models/{used}")
        assert refused.status_code == 409 and "이미지 텍스트화" in refused.json()["detail"]
        assert client.delete(f"/api/llm/models/{added.json()['id']}").status_code == 200
        assert client.delete(f"/api/llm/models/{added.json()['id']}").status_code == 404

        # API로 단계에 새 모델을 넣어도 목록에 생긴다(이전 클라이언트 호환).
        assert client.put("/api/llm/stages/eval_question", json={"model": "other-fake"}).status_code == 200
        listed = client.get("/api/llm/models").json()["items"]
        assert any(m["model"] == "other-fake" and m["used_by"] == ["eval_question"] for m in listed)


def test_paused_build_allows_connection_model_and_stage_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import mailmgr.app.build.api as api

    credentials = MemoryCredentialStore()
    monkeypatch.setattr(api, "WindowsCredentialStore", lambda: credentials)
    monkeypatch.setattr(
        api, "gateway", lambda _: LlmGateway(credentials, tmp_path / "logs", Recorder("pong"))
    )
    settings = Settings(data_dir=tmp_path / "data")
    store = open_store(settings.data_dir)
    with store.batch() as conn:
        # 화면을 쓰는 동안 자동 일시정지된 적재와 같은 상태.
        conn.execute(
            "INSERT INTO build(kind,state,params,created_at) VALUES ('hourly','paused',?, '2026-11-12')",
            (json.dumps({}),),
        )
    store.close()
    company = {
        "name": "company",
        "kind": "openai",
        "base_url": "https://llm.example.invalid/v1",
        "allowed": ["public", "company_mail"],
        "api_key": "test-secret",
    }
    with TestClient(create_app(settings), base_url="http://127.0.0.1:8765") as client:
        tested = client.post("/api/llm/endpoints/test", json={**company, "model": "company-model"})
        assert tested.status_code == 200 and tested.json()["ok"]
        assert client.post("/api/llm/endpoints", json=company).status_code == 200
        assert client.post("/api/llm/endpoints/company/test", json={"model": "company-model"}).json()["ok"]
        added = client.post("/api/llm/models", json={"endpoint": "company", "model": "company-model"})
        assert added.status_code == 200

        # 단계·연결 설정은 LLM 호출마다 다시 읽으므로 적재 중에도 저장한다(다음 호출부터 적용).
        stage = client.put("/api/llm/stages/triage", json={"endpoint": "company", "model": "company-model"})
        assert stage.status_code == 200 and stage.json()["model"] == "company-model"
        assert client.post("/api/llm/stages/triage/reset").status_code == 200
        local = client.post(
            "/api/llm/endpoints",
            json={"name": "ollama", "kind": "openai", "base_url": "http://127.0.0.1:11434"},
        )
        assert local.status_code == 200
    store = open_store(settings.data_dir)
    try:
        assert load_stage(default_config_store(), "triage").endpoint == "company"
        assert store.writer.execute("SELECT state FROM build").fetchone()[0] == "paused"
    finally:
        store.close()


def test_discover_lists_models_and_save_keeps_only_successful_models(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import mailmgr.app.build.api as api

    credentials = MemoryCredentialStore()
    seen: list[str | None] = []

    def lister(ep: object, key: str | None) -> list[str]:
        seen.append(key)
        return ["model-b", "model-a"]

    monkeypatch.setattr(api, "WindowsCredentialStore", lambda: credentials)
    monkeypatch.setattr(
        api, "gateway", lambda _: LlmGateway(credentials, tmp_path / "logs", Recorder("pong"), lister)
    )
    draft = {
        "name": "company",
        "kind": "openai",
        "base_url": "https://llm.example.invalid/v1",
        "allowed": ["public", "company_mail"],
        "api_key": "test-secret",
    }
    with TestClient(create_app(Settings(data_dir=tmp_path)), base_url="http://127.0.0.1:8765") as client:
        found = client.post("/api/llm/endpoints/discover", json=draft).json()
        assert found["ok"] and found["listing_supported"] and found["models"] == ["model-b", "model-a"]
        assert seen == ["test-secret"]  # 저장 전 키는 메모리로만 넘긴다
        assert (
            client.post(
                "/api/llm/endpoints", json={**draft, "models": ["model-a", " ", "model-a"]}
            ).status_code
            == 200
        )
        listed = {(m["endpoint"], m["model"]) for m in client.get("/api/llm/models").json()["items"]}
        assert ("company", "model-a") in listed and ("company", "model-b") not in listed
        assert client.post("/api/llm/endpoints/company/discover").json()["models"] == ["model-b", "model-a"]
        codex = {"name": "codex", "kind": "codex_exec", "base_url": "codex", "allowed": ["public"]}
        manual = client.post("/api/llm/endpoints/discover", json=codex).json()
        assert manual["listing_supported"] is False and manual["models"] == []


def test_discover_failure_reports_reason_without_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import mailmgr.app.build.api as api

    def lister(ep: object, key: str | None) -> list[str]:
        raise PermissionError(f"401 invalid key {key}")

    monkeypatch.setattr(
        api, "gateway", lambda _: LlmGateway(MemoryCredentialStore(), tmp_path / "logs", Recorder(), lister)
    )
    with TestClient(create_app(Settings(data_dir=tmp_path)), base_url="http://127.0.0.1:8765") as client:
        result = client.post(
            "/api/llm/endpoints/discover",
            json={"name": "company", "base_url": "https://llm.example.invalid/v1", "api_key": "test-secret"},
        ).json()
        assert result["ok"] is False and "PermissionError" in result["detail"]
        assert "test-secret" not in str(result)


def test_endpoint_delete_removes_models_and_key_but_protects_used(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import mailmgr.app.build.api as api

    credentials = MemoryCredentialStore()
    monkeypatch.setattr(api, "WindowsCredentialStore", lambda: credentials)
    draft = {"name": "company", "base_url": "https://llm.example.invalid/v1", "api_key": "test-secret"}
    with TestClient(create_app(Settings(data_dir=tmp_path)), base_url="http://127.0.0.1:8765") as client:
        assert client.post("/api/llm/endpoints", json={**draft, "models": ["m"]}).status_code == 200
        assert (
            client.put(
                "/api/llm/stages/eval_question", json={"endpoint": "company", "model": "m"}
            ).status_code
            == 200
        )
        used = client.delete("/api/llm/endpoints/company")
        assert used.status_code == 409 and "평가 질문" in used.json()["detail"]
        assert (
            client.put(
                "/api/llm/stages/eval_question", json={"endpoint": "ollama", "model": "gemma4:e4b"}
            ).status_code
            == 200
        )
        assert client.delete("/api/llm/endpoints/company").status_code == 200
        assert all(m["endpoint"] != "company" for m in client.get("/api/llm/models").json()["items"])
        assert all(ep["name"] != "company" for ep in client.get("/api/llm/endpoints").json()["items"])
        assert credentials.get("company") is None
        assert client.delete("/api/llm/endpoints/company").status_code == 404
        assert client.delete("/api/llm/endpoints/ollama").status_code == 400


def test_stage_token_values_are_saved_and_validated(tmp_path: Path) -> None:
    with TestClient(create_app(Settings(data_dir=tmp_path)), base_url="http://127.0.0.1:8765") as client:
        saved = client.put(
            "/api/llm/stages/attachment_description", json={"max_tokens": 1024, "num_ctx": 8192}
        )
        assert saved.status_code == 200
        assert (saved.json()["max_tokens"], saved.json()["num_ctx"]) == (1024, 8192)
        assert (
            client.put(
                "/api/llm/stages/attachment_description", json={"max_tokens": 8192, "num_ctx": 8192}
            ).status_code
            == 400
        )
        assert client.put("/api/llm/stages/attachment_description", json={"num_ctx": 100}).status_code == 422


def test_blank_key_reuses_this_apps_saved_key_for_same_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """2026-11-26 e2e: 새 설정 폴더에서 같은 이름 연결을 키 칸을 비워 시험하면, 이 앱이 Windows 자격 증명에
    저장해 둔 같은 이름 키를 쓰지 않아 401만 보였다. 안내문은 "빈 칸이면 기존 키를 유지"였다."""
    import mailmgr.app.build.api as api

    recorder = Recorder("pong")
    credentials = MemoryCredentialStore()
    credentials.set("nvidia", "saved-secret")
    keys: list[str | None] = []
    monkeypatch.setattr(api, "WindowsCredentialStore", lambda: credentials)

    def lister(ep: Any, key: str | None) -> list[str]:
        keys.append(key)
        return ["remote-model"]

    monkeypatch.setattr(
        api, "gateway", lambda _: LlmGateway(credentials, tmp_path / "logs", recorder, lister)
    )
    draft = {"name": "nvidia", "kind": "openai", "base_url": "http://127.0.0.1:9999/v1"}
    with TestClient(create_app(Settings(data_dir=tmp_path)), base_url="http://127.0.0.1:8765") as client:
        found = client.post("/api/llm/endpoints/discover", json=draft).json()
        assert found["ok"] and keys == ["saved-secret"], found
        assert client.post("/api/llm/endpoints", json=draft).status_code == 200
        assert client.get("/api/llm/endpoints/nvidia/key").json() == {"api_key": "saved-secret"}
        assert next(e for e in client.get("/api/llm/endpoints").json()["items"] if e["name"] == "nvidia")[
            "has_key"
        ]


def test_auth_failure_tells_to_check_api_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import mailmgr.app.build.api as api

    credentials = MemoryCredentialStore()
    monkeypatch.setattr(api, "WindowsCredentialStore", lambda: credentials)

    def lister(ep: Any, key: str | None) -> list[str]:
        raise RuntimeError("Error code: 401 - Unauthorized")

    monkeypatch.setattr(
        api, "gateway", lambda _: LlmGateway(credentials, tmp_path / "logs", Recorder("x"), lister)
    )
    draft = {"name": "nvidia", "kind": "openai", "base_url": "http://127.0.0.1:9999/v1"}
    with TestClient(create_app(Settings(data_dir=tmp_path)), base_url="http://127.0.0.1:8765") as client:
        found = client.post("/api/llm/endpoints/discover", json=draft).json()
    assert not found["ok"] and "API 키" in found["detail"], found


def test_llm_routes_do_not_block_event_loop() -> None:
    """설정 파일을 읽는 동기 작업이라 스레드에서 돌아야 한다(async면 서버 전체 요청이 기다린다)."""
    import inspect

    from fastapi.routing import APIRoute

    from mailmgr.app.llm_api import make_router

    routes = [r for r in make_router(lambda: None).routes if isinstance(r, APIRoute)]  # type: ignore[arg-type,return-value]
    assert routes
    assert [r.path for r in routes if inspect.iscoroutinefunction(r.endpoint)] == []


def test_single_stage_read_for_main_model_picker(tmp_path: Path) -> None:
    """질문 탭 모델 단추는 단계 22개 전체 대신 qa_main 하나만 읽는다."""
    app = create_app(Settings(data_dir=tmp_path, web_dist=tmp_path / "no-web"))
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        one = client.get("/api/llm/stages/qa_main")
        assert one.status_code == 200
        listed = {s["stage"]: s for s in client.get("/api/llm/stages").json()["items"]}["qa_main"]
        assert one.json() == listed
        assert client.get("/api/llm/stages/no_such_stage").status_code == 404
