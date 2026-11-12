"""등재 규칙 재적용은 자기 LLM 이력을 복원하고 새 추론 비용을 만들지 않는다."""

import pytest

from mailmgr.core.config import default_config_store
from mailmgr.core.store import Store
from mailmgr.features.triage.service import Triager, current_state, preview_apply
from mailmgr.features.triage.user_rules import delete_rule, save_sender_rule

from .test_template_reuse import add_mail, classifier
from .test_template_reuse import store as store


@pytest.mark.parametrize("reapply", [True, False])
@pytest.mark.parametrize("kind", ["direct", "template_reuse", "llm_unsure"])
def test_rule_roundtrip_restores_latest_llm_history_without_calls(
    store: Store, kind: str, reapply: bool
) -> None:
    add_mail(store, 1)
    conn = store.writer
    conn.execute(
        "INSERT INTO ai_run(id,stage,endpoint,model,prompt_version,params,started_at,finished_at)"
        " VALUES(1,'triage','ollama','fake','1','{}','then','then')"
    )
    conn.execute(
        "INSERT INTO triage_result(mail_id,state,decided_by,confidence,reason,decided_at)"
        " VALUES(1,'indexed','llm',0.99,'오래된 판정','before')"
    )
    rule_id = {"direct": None, "template_reuse": "template_reuse:123", "llm_unsure": "llm_unsure"}[kind]
    decided_by = "default" if kind == "llm_unsure" else "llm"
    run_id = None if kind == "template_reuse" else 1
    conn.execute(
        "INSERT INTO triage_result(mail_id,state,decided_by,rule_id,confidence,reason,ai_run_id,decided_at)"
        " VALUES(1,'record_only',?,?,0.42,'가장 최근 LLM 판정',?,'then')",
        (decided_by, rule_id, run_id),
    )
    query = (
        "SELECT state,decided_by,rule_id,confidence,reason,ai_run_id"
        " FROM triage_result ORDER BY id DESC LIMIT 1"
    )
    expected = tuple(conn.execute(query).fetchone())
    classify, calls = classifier("indexed")
    triager = Triager(conn, classify)
    rid = save_sender_rule(default_config_store(), "robot@example.test", "excluded")
    triager.triage(1, reapply=reapply)
    assert current_state(conn, 1) == "excluded" and calls == []
    delete_rule(default_config_store(), rid)
    triager.triage(1, reapply=reapply)
    assert calls == []
    restored = tuple(conn.execute(query).fetchone())
    assert restored == expected
    count = conn.execute("SELECT COUNT(*) FROM triage_result").fetchone()[0]
    triager.triage(1, reapply=reapply)
    assert calls == [] and conn.execute("SELECT COUNT(*) FROM triage_result").fetchone()[0] == count
    assert preview_apply(conn)["llm_count"] == 0
    assert conn.execute("SELECT COUNT(*) FROM decision_request").fetchone()[0] == 0


def test_rule_only_mail_calls_llm_once_after_rule_removed(store: Store) -> None:
    add_mail(store, 1)
    conn = store.writer
    classify, calls = classifier("indexed")
    triager = Triager(conn, classify)
    rid = save_sender_rule(default_config_store(), "robot@example.test", "excluded")
    triager.triage(1, reapply=True)
    assert calls == [] and current_state(conn, 1) == "excluded"
    delete_rule(default_config_store(), rid)
    assert preview_apply(conn)["llm_count"] == 1
    triager.triage(1, reapply=True)
    assert len(calls) == 1 and current_state(conn, 1) == "indexed"
    assert preview_apply(conn)["llm_count"] == 0
    triager.triage(1, reapply=True)
    assert len(calls) == 1


def test_apply_preview_api_skips_own_history_and_counts_rule_only_mail(store: Store, tmp_path) -> None:
    from fastapi.testclient import TestClient

    from mailmgr.app.config import Settings
    from mailmgr.app.server import create_app

    add_mail(store, 1)
    add_mail(store, 2, "other@example.test")
    classify, calls = classifier("indexed")
    triager = Triager(store.writer, classify)
    triager.triage(1)
    rid = save_sender_rule(default_config_store(), "other@example.test", "excluded")
    triager.triage(2)
    delete_rule(default_config_store(), rid)
    calls.clear()
    with TestClient(
        create_app(Settings(data_dir=store.data_dir, web_dist=tmp_path / "none")),
        base_url="http://127.0.0.1:8765",
    ) as client:
        assert client.get("/api/rules/apply-preview").json()["llm_count"] == 1
    triager.triage(1, reapply=True)
    triager.triage(2, reapply=True)
    assert len(calls) == 1
