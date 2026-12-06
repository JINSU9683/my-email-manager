"""설정은 메일 DB 잠금·데이터 수명과 독립적이다."""

from pathlib import Path

import pytest


def test_packaged_prompts_match_original_constant_bytes() -> None:
    import hashlib
    import json
    from importlib.resources import files

    # 5bd4c0f 상수를 Markdown으로 옮긴 직후 바이트 일치를 확인한 스냅샷.
    hashes = json.loads(Path(__file__).with_name("prompt_hashes.json").read_text(encoding="utf-8"))
    for name, expected in hashes.items():
        assert hashlib.sha256(files("mailmgr").joinpath("prompts", name).read_bytes()).hexdigest() == expected


def test_editor_change_and_broken_yaml_keep_last_good(tmp_path: Path) -> None:
    from mailmgr.core.config import ConfigBrokenError, ConfigStore

    config = ConfigStore(tmp_path)
    config.set("viewer.block_external_images", True)
    path = tmp_path / "settings.yaml"
    path.write_text("version: 1\n# 사용자 주석\nviewer: {block_external_images: false}\n", encoding="utf-8")
    assert config.get("viewer.block_external_images") is False
    config.set("mailbox.show_interpretation_pending", True)
    assert "# 사용자 주석" in path.read_text(encoding="utf-8")
    path.write_text("version: 1\nviewer: [\n", encoding="utf-8")
    assert config.get("mailbox.show_interpretation_pending") is True
    assert config.errors()[0].line >= 2
    with pytest.raises(ConfigBrokenError):
        config.set("viewer.block_external_images", True)
    path.write_text("version: 1\n", encoding="utf-8")
    assert config.errors() == []


def test_settings_config_dir_from_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from mailmgr.app.config import Settings

    monkeypatch.setenv("MAILMGR_CONFIG_DIR", str(tmp_path))
    assert Settings.from_env().config_dir == tmp_path


def test_llm_prompt_editor_changes_hash_and_history(tmp_path: Path) -> None:
    from dataclasses import replace

    from mailmgr.core.config import ConfigStore
    from mailmgr.core.llm import load_stage, save_stage
    from mailmgr.core.llm.prompts import history, remember_prompt

    config = ConfigStore(tmp_path)
    original = load_stage(config, "triage")
    save_stage(config, replace(original, system_prompt="수정한 지시문"))
    first = load_stage(config, "triage")
    assert first.prompt_version != original.prompt_version
    config.path("prompts/triage.md").write_text("편집기에서 바꾼 지시문", encoding="utf-8")
    second = load_stage(config, "triage")
    assert second.system_prompt == "편집기에서 바꾼 지시문"
    assert second.prompt_version != first.prompt_version
    remember_prompt(config, second)
    assert any(x["version"] == second.prompt_version for x in history(config, "triage"))


def test_rule_ids_survive_delete_reorder_and_new_data(tmp_path: Path) -> None:
    from mailmgr.core.config import ConfigStore
    from mailmgr.features.triage.user_rules import delete_rule, load_rules, reorder_rules, save_sender_rule

    config = ConfigStore(tmp_path)
    first = save_sender_rule(config, "one@example.test", "excluded")
    second = save_sender_rule(config, "two@example.test", "indexed")
    reorder_rules(config, [first, second])
    assert [r.id for r in load_rules(config)] == [first, second]
    delete_rule(config, second)
    third = save_sender_rule(ConfigStore(tmp_path), "three@example.test", "record_only")
    assert third > second
    assert save_sender_rule(config, "one@example.test", "record_only") == first


def test_legacy_export_preserves_settings_rules_history_and_decision(tmp_path: Path) -> None:
    import json

    from features.triage.test_template_reuse import add_mail
    from mailmgr.app.assembly import MIGRATIONS
    from mailmgr.app.config_export import export_legacy
    from mailmgr.core.config import ConfigStore
    from mailmgr.core.llm import load_stage
    from mailmgr.core.llm.defaults import default_stages
    from mailmgr.core.llm.prompts import history
    from mailmgr.core.store import Store
    from mailmgr.features.triage.service import Triager, current_state
    from mailmgr.features.triage.user_rules import load_rules

    config = ConfigStore(tmp_path / "config")
    db = Store(tmp_path / "data")
    db.migrate(MIGRATIONS)
    add_mail(db, 1, "one@example.test")
    conn = db.writer
    conn.execute(
        "INSERT INTO triage_result(mail_id,state,decided_by,rule_id,reason,decided_at)"
        " VALUES(1,'excluded','rule','user_rule:7','사용자 규칙','2026-01-01')"
    )
    before_state = current_state(conn, 1)
    conn.execute(
        "INSERT INTO llm_endpoint VALUES('ollama','openai','http://127.0.0.1:11434','[\"public\",\"company_mail\"]',NULL)"
    )
    prompt = default_stages()["triage"].system_prompt
    conn.execute(
        "INSERT INTO llm_stage(stage,endpoint,model,system_prompt) VALUES('triage','ollama','custom',?)",
        (prompt,),
    )
    conn.execute(
        "INSERT INTO user_rule(id,name,enabled,position,conditions,exceptions,state,created_at,updated_at)"
        " VALUES(7,'사용자 규칙',1,4,?, '[]','excluded','2026-01-01','2026-02-02')",
        (json.dumps([dict(kind="sender", values=["one@example.test"])]),),
    )
    snapshot = json.dumps(
        dict(stage="triage", endpoint="ollama", model="old", system_prompt="옛 지시문", retry_prompt=None)
    )
    conn.execute(
        "INSERT INTO llm_stage_history(stage,action,before_config,after_config,created_at)"
        " VALUES('triage','update',?,?, '2026-01-01T00:00:00Z')",
        (snapshot, snapshot),
    )
    conn.execute("INSERT INTO setting VALUES('viewer.block_external_images','true')")
    conn.execute("INSERT INTO setting VALUES('attachments.office','true')")
    # AUTOINCREMENT의 삭제된 번호도 재사용하면 과거 triage_result와 충돌한다.
    conn.execute("UPDATE sqlite_sequence SET seq=42 WHERE name='user_rule'")
    assert export_legacy(conn, config)
    assert load_stage(config, "triage").model == "custom"
    assert not config.path("prompts/triage.md").exists()
    rules = load_rules(config)
    assert (rules[0].id, rules[0].state) == (7, "excluded")
    assert config.read_yaml("rules.yaml")["next_id"] == 43
    Triager(conn, None, config).triage(1, reapply=True)
    assert current_state(conn, 1) == before_state == "excluded"
    assert conn.execute("SELECT COUNT(*) FROM ai_run").fetchone()[0] == 0
    assert config.get("viewer.block_external_images") is True
    assert config.get("attachments.office") is True
    assert any(item["after"]["system_prompt"] == "옛 지시문" for item in history(config, "triage"))
    conn.execute("UPDATE llm_stage SET model='ignored'")
    assert not export_legacy(conn, config)
    assert load_stage(config, "triage").model == "custom"
    assert conn.execute("SELECT COUNT(*) FROM user_rule").fetchone()[0] == 1
    db.close()


def test_legacy_export_keeps_korean_endpoint_name(tmp_path: Path) -> None:
    """예전 연결 저장 API는 한글 이름을 받았다. 옮기기가 이를 거부하면 서버가 시작하지 못한다."""
    from mailmgr.app.assembly import MIGRATIONS
    from mailmgr.app.config_export import export_legacy
    from mailmgr.core.config import ConfigStore
    from mailmgr.core.llm import load_endpoint, load_stage
    from mailmgr.core.store import Store

    config = ConfigStore(tmp_path / "config")
    db = Store(tmp_path / "data")
    db.migrate(MIGRATIONS)
    conn = db.writer
    name, model = "사내API", "nvidia/nemotron-3.5-super-vl"
    conn.execute(
        "INSERT INTO llm_endpoint VALUES(?,'openai','https://llm.example.test/v1','[\"company_mail\"]',?)",
        (name, name),
    )
    conn.execute("INSERT INTO llm_model(endpoint,model,created_at) VALUES(?,?,'2026-11-12')", (name, model))
    conn.execute("INSERT INTO llm_stage(stage,endpoint,model) VALUES('triage',?,?)", (name, model))

    assert export_legacy(conn, config)

    assert config.errors() == []
    assert load_endpoint(config, "사내API").base_url == "https://llm.example.test/v1"
    assert load_stage(config, "triage").endpoint == "사내API"
    db.close()


@pytest.mark.timing
def test_settings_saves_ignore_mail_write_transaction(tmp_path: Path) -> None:
    from time import monotonic

    from fastapi.testclient import TestClient

    from mailmgr.app.config import Settings
    from mailmgr.app.server import create_app
    from mailmgr.core.store import Store

    settings = Settings(data_dir=tmp_path / "data", web_dist=tmp_path / "no-web")
    with TestClient(create_app(settings), base_url="http://127.0.0.1:8765") as client:
        db = Store(settings.data_dir)
        db.writer.execute(
            "INSERT INTO build(kind,state,pause_reason,created_at)"
            " VALUES('initial','paused','user','2026-11-12T00:00:00Z')"
        )
        db.writer.execute("BEGIN IMMEDIATE")
        try:
            calls = [
                ("PUT", "/api/llm/stages/triage", dict(system_prompt="파일에 저장")),
                ("POST", "/api/settings/viewer", dict(block_external_images=True)),
                ("POST", "/api/settings/mailbox", dict(show_interpretation_pending=True)),
                ("POST", "/api/settings/office", dict(enabled=True)),
                ("POST", "/api/settings/interpretation-window", dict(start="03:00", end="08:00")),
                (
                    "POST",
                    "/api/rules",
                    dict(
                        name="시험",
                        enabled=True,
                        state="excluded",
                        conditions=[dict(kind="sender", values=["one@example.test"])],
                        exceptions=[],
                    ),
                ),
                (
                    "POST",
                    "/api/llm/endpoints",
                    dict(
                        name="company",
                        kind="openai",
                        base_url="http://127.0.0.1:9999/v1",
                        allowed=["public", "company_mail"],
                    ),
                ),
                ("POST", "/api/llm/models", dict(endpoint="company", model="local-fake")),
            ]
            started = monotonic()
            for method, url, body in calls:
                response = client.request(method, url, json=body)
                assert response.status_code == 200, (url, response.text)
            assert monotonic() - started < 2  # SQLite busy_timeout(5초)보다 짧다.
        finally:
            db.writer.execute("ROLLBACK")
            db.close()


def test_settings_survive_data_directory_reset(tmp_path: Path) -> None:
    import shutil
    from dataclasses import replace

    from langchain_core.messages import HumanMessage

    from core.test_llm import Recorder
    from mailmgr.app.assembly import open_store
    from mailmgr.core.config import ConfigStore
    from mailmgr.core.llm import (
        Endpoint,
        EndpointKind,
        LlmGateway,
        MemoryCredentialStore,
        load_endpoint,
        load_stage,
        save_endpoint,
        save_stage,
    )
    from mailmgr.features.triage.user_rules import load_rules, save_sender_rule

    data, directory = tmp_path / "data", tmp_path / "settings"
    credentials = MemoryCredentialStore()
    credentials.set("credential-reference", "synthetic-key")
    db = open_store(data, directory)
    config = db.config
    save_endpoint(
        config,
        Endpoint(
            "company",
            EndpointKind.OPENAI,
            "http://127.0.0.1:9999",
            "credential-reference",
        ),
    )
    save_stage(
        config,
        replace(
            load_stage(config, "triage"), endpoint="company", model="fake", system_prompt="보존할 지시문"
        ),
    )
    ident = save_sender_rule(config, "one@example.test", "excluded")
    db.close()
    assert data.resolve().is_relative_to(tmp_path.resolve())
    shutil.rmtree(data)
    db = open_store(data, directory)
    try:
        reopened = ConfigStore(directory)
        assert load_endpoint(reopened, "company").credential_name == "credential-reference"
        assert load_stage(reopened, "triage").system_prompt == "보존할 지시문"
        assert load_rules(reopened)[0].id == ident
        recorder = Recorder("ok")
        gateway = LlmGateway(credentials, recorder, config=reopened)
        gateway.invoke(db.writer, "triage", [HumanMessage("합성 메일")])
        assert recorder.calls[0][2] == "synthetic-key"
        assert "synthetic-key" not in reopened.path("settings.yaml").read_text(encoding="utf-8")
    finally:
        db.close()


def test_gateway_editor_change_records_retrievable_hash(tmp_path: Path) -> None:
    from langchain_core.messages import HumanMessage

    from core.test_llm import Recorder
    from mailmgr.app.assembly import open_store
    from mailmgr.core.llm import LlmGateway, MemoryCredentialStore
    from mailmgr.core.llm.prompts import history

    db = open_store(tmp_path / "data")
    recorder = Recorder("ok")
    gateway = LlmGateway(MemoryCredentialStore(), recorder, config=db.config)
    try:
        first = gateway.invoke(db.writer, "triage", [HumanMessage("合成")])
        path = db.config.path("prompts/triage.md")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("편집기에서 변경", encoding="utf-8")
        second = gateway.invoke(db.writer, "triage", [HumanMessage("合成")])
        versions = [
            db.writer.execute("SELECT prompt_version FROM ai_run WHERE id=?", (r.ai_run_id,)).fetchone()[0]
            for r in (first, second)
        ]
        assert versions[0] != versions[1]
        assert recorder.sent[-1][0].content == "편집기에서 변경"
        snapshot = next(item for item in history(db.config, "triage") if item["version"] == versions[1])
        assert snapshot["content"] == "편집기에서 변경"
    finally:
        db.close()


def test_broken_yaml_health_and_save_refusal(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    from mailmgr.app.config import Settings
    from mailmgr.app.server import create_app
    from mailmgr.core.config import default_config_store

    with TestClient(
        create_app(Settings(data_dir=tmp_path / "data")), base_url="http://127.0.0.1:8765"
    ) as client:
        assert client.post("/api/settings/viewer", json=dict(block_external_images=True)).status_code == 200
        config = default_config_store()
        path = config.path("settings.yaml")
        broken = "version: 1\nviewer:\n  block_external_images: 잘못된 값\n"
        path.write_text(broken, encoding="utf-8")
        health = client.get("/api/health").json()
        assert health["status"] == "ok"
        assert health["config_errors"][0]["line"] == 3
        assert "참/거짓" in health["config_errors"][0]["message"]
        assert client.get("/api/settings/viewer").json()["block_external_images"] is True
        assert client.post("/api/settings/viewer", json=dict(block_external_images=False)).status_code == 409
        assert path.read_text(encoding="utf-8") == broken
        assert client.get("/api/settings/config").json()["errors"]


def test_two_processes_preserve_concurrent_updates(tmp_path: Path) -> None:
    import subprocess
    import sys

    from mailmgr.core.config import ConfigStore

    script = """
import sys
from pathlib import Path
from mailmgr.core.config import ConfigStore
config = ConfigStore(Path(sys.argv[1]))
for _ in range(30):
    def increment(doc):
        doc['count'] = doc.get('count', 0) + 1
    config.update_yaml('counter.yaml', increment)
"""
    processes = [subprocess.Popen([sys.executable, "-c", script, str(tmp_path)]) for _ in range(2)]
    for process in processes:
        assert process.wait(timeout=30) == 0
    assert ConfigStore(tmp_path).read_yaml("counter.yaml")["count"] == 60


def test_office_setting_changes_apply_to_next_job(tmp_path: Path) -> None:
    from mailmgr.app.assembly import handlers, open_store
    from mailmgr.app.config import Settings

    db = open_store(tmp_path / "data")
    try:
        settings = Settings(data_dir=db.data_dir)
        db.config.set("attachments.office_enabled", True)
        first = handlers(db, settings, None)["attachments.office"]
        db.config.set("attachments.office_enabled", False)
        assert first.enabled(db.writer) is True
        second = handlers(db, settings, None)["attachments.office"]
        assert second.enabled(db.writer) is False
    finally:
        db.close()


def test_broken_rule_shape_keeps_last_good_without_overwrite(tmp_path: Path) -> None:
    from mailmgr.core.config import ConfigBrokenError, ConfigStore
    from mailmgr.features.triage.user_rules import load_rules, save_sender_rule

    config = ConfigStore(tmp_path)
    ident = save_sender_rule(config, "one@example.test", "excluded")
    assert load_rules(config)[0].id == ident
    config.path("rules.yaml").write_text("version: 1\nnext_id: 8\nrules: [{id: 7}]\n", encoding="utf-8")
    assert load_rules(config)[0].id == ident
    with pytest.raises(ConfigBrokenError):
        save_sender_rule(config, "two@example.test", "indexed")


def test_invalid_stage_path_is_reported_as_config_error(tmp_path: Path) -> None:
    from mailmgr.core.config import ConfigStore
    from mailmgr.core.llm.config import list_stages

    config = ConfigStore(tmp_path)
    config.path("settings.yaml").write_text(
        "version: 1\nllm:\n  stages:\n    ../../outside: {endpoint: ollama, model: fake}\n", encoding="utf-8"
    )
    assert config.errors()
    assert all(st.stage != "../../outside" for st in list_stages(config))


@pytest.mark.parametrize(
    "command",
    [
        ["serve"],
        ["run", "nightly"],
        ["llm", "set-key", "fake"],
        ["notify"],
        ["debug", "restored", "1"],
        ["repair", "restored-subjects"],
    ],
)
@pytest.mark.parametrize("before", [True, False])
def test_common_cli_config_dir(
    command: list[str], before: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mailmgr.app import cli, restored_cli
    from mailmgr.app.build import run_cli
    from mailmgr.app.config import Settings

    received = []
    from types import SimpleNamespace

    def app(settings: Settings) -> SimpleNamespace:
        received.append(settings.config_dir)
        return SimpleNamespace(state=SimpleNamespace())

    monkeypatch.setattr(cli, "create_app", app)
    monkeypatch.setattr(cli.uvicorn.Server, "run", lambda self, sockets=None: None)
    monkeypatch.setattr(run_cli, "run_once", lambda settings, kind: received.append(settings.config_dir) or 0)
    monkeypatch.setattr(cli, "_llm", lambda args: received.append(Settings.from_env().config_dir) or 0)
    monkeypatch.setattr(
        restored_cli, "restored_command", lambda *args: received.append(Settings.from_env().config_dir) or 0
    )
    option = ["--config-dir", str(tmp_path / "chosen")]
    try:
        cli.main([*option, *command] if before else [*command, *option])
    except SystemExit as exc:
        assert exc.code == 0
    assert received == [tmp_path / "chosen"]


@pytest.mark.parametrize(
    ("old", "new", "new_exists"),
    [("qa_reader", "qa_explore", False), ("qa_evidence", "qa_semantic_search", True)],
)
def test_renames_legacy_qa_stage_yaml_and_prompt_files(tmp_path, old, new, new_exists):
    from mailmgr.core.config import ConfigStore
    from mailmgr.core.llm import list_models, load_stage
    from mailmgr.core.llm.config import list_stages
    from mailmgr.core.llm.prompts import history

    config = ConfigStore(tmp_path)
    config.set(f"llm.stages.{old}", {"endpoint": "ollama", "model": "old-model", "max_tokens": 777})
    config.set("llm.models", [{"id": 1, "endpoint": "ollama", "model": "old-model", "created_at": "now"}])
    config._atomic_write(f"prompts/{old}.md", "original prompt\n")
    config._atomic_write(f"prompts/{old}.retry.md", "retry prompt\n")
    config._atomic_write(f".history/{old}/20261123T000000-abc.md", "archived prompt")
    if new_exists:
        config.set(f"llm.stages.{new}", {"endpoint": "ollama", "model": "new-model"})
        config._atomic_write(f"prompts/{new}.md", "new prompt\n")
    stage = load_stage(config, new)
    assert stage.model == ("new-model" if new_exists else "old-model")
    assert stage.system_prompt == ("new prompt" if new_exists else "original prompt")
    assert stage.retry_prompt == "retry prompt"
    assert old not in config.get("llm.stages")
    assert not config.path(f"prompts/{old}.md").exists()
    assert config.path(f"prompts/{new}.md").exists()
    assert new in {stage.stage for stage in list_stages(config)}
    assert old not in {stage.stage for stage in list_stages(config)}
    legacy_model = next(model for model in list_models(config) if model.model == "old-model")
    assert legacy_model.id == 1
    assert (new in legacy_model.used_by) is not new_exists
    assert history(config, new)[0]["after"]["system_prompt"] == "archived prompt"
    assert not config.path(f".history/{old}/20261123T000000-abc.md").exists()


def test_renames_legacy_db_qa_stages_runs_and_history(tmp_path):
    from mailmgr.app.assembly import MIGRATIONS, open_store
    from mailmgr.core.llm import load_stage
    from mailmgr.core.llm.prompts import history
    from mailmgr.core.store import Store

    data, config = tmp_path / "data", tmp_path / "config"
    old_db = Store(data)
    old_db.migrate([m for m in MIGRATIONS if m.namespace != "core.llm" or m.version <= 9])
    conn = old_db.writer
    conn.execute("INSERT INTO llm_endpoint VALUES('ollama','openai','http://127.0.0.1:11434','[]',NULL)")
    conn.executemany(
        "INSERT INTO llm_stage(stage,endpoint,model) VALUES(?,'ollama',?)",
        [("qa_reader", "old-explore"), ("qa_evidence", "old-search"), ("qa_semantic_search", "new-search")],
    )
    conn.execute(
        "INSERT INTO llm_stage_history(stage,action,before_config,after_config,created_at)"
        " VALUES('qa_evidence','edit',?,?,'2026-11-23T00:00:00Z')",
        ('{"system_prompt":"first"}', '{"system_prompt":"last"}'),
    )
    conn.executemany(
        "INSERT INTO ai_run(stage,endpoint,model,prompt_version,params,started_at,finished_at)"
        " VALUES(?,'ollama','synthetic','unchanged','{}','now','now')",
        [("qa_reader",), ("qa_evidence",), ("qa_semantic_search",)],
    )
    old_db.close()

    store = open_store(data, config)
    try:
        assert load_stage(store.config, "qa_explore").model == "old-explore"
        assert load_stage(store.config, "qa_semantic_search").model == "new-search"
        assert [
            tuple(row) for row in store.writer.execute("SELECT stage,prompt_version FROM ai_run ORDER BY id")
        ] == [
            ("qa_explore", "unchanged"),
            ("qa_semantic_search", "unchanged"),
            ("qa_semantic_search", "unchanged"),
        ]
        assert {h["after"]["system_prompt"] for h in history(store.config, "qa_semantic_search")} >= {
            "first",
            "last",
        }
        assert store.writer.execute("PRAGMA foreign_key_check").fetchall() == []
        assert store.migrate(MIGRATIONS) == []
    finally:
        store.close()


def test_get_returns_copy_without_copying_whole_document(tmp_path: Path, monkeypatch) -> None:
    """키 하나 읽기는 그 값만 복사한다. 고쳐도 다음 읽기에 번지지 않는다."""
    import copy

    from mailmgr.core.config import ConfigStore

    config = ConfigStore(tmp_path)
    config.set("viewer.block_external_images", True)
    config.set("mailbox.show_interpretation_pending", True)
    config.get("viewer.block_external_images")  # 캐시 채우기
    copied: list[object] = []
    original = copy.deepcopy

    def spy(value, memo=None):
        if memo is None:
            copied.append(value)
        return original(value, memo)

    monkeypatch.setattr(copy, "deepcopy", spy)
    viewer = config.get("viewer")
    assert len(copied) == 1 and "block_external_images" in copied[0] and "mailbox" not in copied[0]
    viewer["block_external_images"] = False
    assert config.get("viewer.block_external_images") is True


def test_legacy_endpoint_allowed_key_is_ignored_without_error(tmp_path: Path) -> None:
    """기존 settings.yaml에 남은 llm.endpoints[].allowed 키는 오류 없이 무시하고 읽는다."""
    from mailmgr.core.config import ConfigStore
    from mailmgr.core.llm import Endpoint, EndpointKind, load_endpoint

    (tmp_path / "settings.yaml").write_text(
        "version: 1\n"
        "llm:\n"
        "  endpoints:\n"
        "    - name: company\n"
        "      kind: openai\n"
        "      base_url: https://llm.company.invalid/v1\n"
        "      allowed: [public, company_mail]\n"
        "      credential_name: company\n",
        encoding="utf-8",
    )
    config = ConfigStore(tmp_path)
    assert config.errors() == []
    assert load_endpoint(config, "company") == Endpoint(
        "company", EndpointKind.OPENAI, "https://llm.company.invalid/v1", "company"
    )
