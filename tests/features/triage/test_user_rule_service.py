"""합성 메일로 규칙 우선순위·마이그레이션·API·재적용을 검증한다."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from mailmgr.app.assembly import MIGRATIONS
from mailmgr.app.config import Settings
from mailmgr.app.server import create_app
from mailmgr.core.config import default_config_store
from mailmgr.core.store import Store
from mailmgr.features.triage.domain.user_rules import Condition, UserRule
from mailmgr.features.triage.service import Triager, answer_request, current_state, set_override
from mailmgr.features.triage.user_rules import delete_rule, load_rules, save_rule, save_sender_rule

from .test_template_reuse import add_mail, classifier
from .test_template_reuse import store as store


def test_rule_precedes_llm_and_user_answers_precede_rule(store: Store) -> None:
    classify, calls = classifier()
    for mid in range(1, 4):
        add_mail(store, mid)
    rid = save_sender_rule(default_config_store(), "robot@example.test", "excluded")
    set_override(store.writer, 2, "indexed")
    store.writer.execute(
        "INSERT INTO decision_request(id,kind,group_key,title,default_state,created_at)"
        " VALUES(1,'triage_sender','robot@example.test','시험','indexed','now')"
    )
    store.writer.execute("INSERT INTO decision_request_mail(request_id,mail_id) VALUES(1,3)")
    answer_request(store.writer, 1, "record_only")
    triager = Triager(store.writer, classify)
    for mid in range(1, 4):
        triager.triage(mid, reapply=True)
    assert calls == []
    assert [current_state(store.writer, mid) for mid in range(1, 4)] == ["excluded", "indexed", "record_only"]
    assert store.writer.execute("SELECT rule_id FROM triage_result").fetchone()[0] == f"user_rule:{rid}"
    assert store.writer.execute("SELECT COUNT(*) FROM triage_result").fetchone()[0] == 1


def test_sender_migration_preserves_state_and_order(tmp_path: Path) -> None:
    s = Store(tmp_path / "old")
    s.migrate([m for m in MIGRATIONS if m.namespace != "triage" or m.version < 3])
    s.writer.executemany(
        "INSERT INTO sender_rule(pattern,state,created_at) VALUES(?,?,?)",
        [("@example.test", "excluded", "then"), ("robot@example.test", "indexed", "then")],
    )
    s.migrate(MIGRATIONS)
    from mailmgr.app.config_export import export_legacy

    export_legacy(s.writer, default_config_store())
    rules = load_rules(default_config_store())
    assert [r.conditions[0].values for r in rules] == [("robot@example.test",), ("@example.test",)]
    assert [r.state for r in rules] == ["indexed", "excluded"]
    s.migrate(MIGRATIONS)
    assert len(load_rules(default_config_store())) == 2
    s.close()


def test_answer_rule_updates_new_store_only(store: Store) -> None:
    add_mail(store, 1)
    classify, _ = classifier("indexed", 0.3)
    Triager(store.writer, classify).triage(1)
    rid = store.writer.execute("SELECT id FROM decision_request").fetchone()[0]
    answer_request(store.writer, rid, "excluded", make_rule=True)
    rule = load_rules(default_config_store())[0]
    assert rule.conditions == (Condition("sender", ("robot@example.test",)),)
    assert rule.state == "excluded"
    assert save_sender_rule(default_config_store(), "robot@example.test", "record_only") == rule.id
    assert len(load_rules(default_config_store())) == 1
    assert store.writer.execute("SELECT COUNT(*) FROM sender_rule").fetchone()[0] == 0


def test_user_rule_precedes_conversation_and_legacy_name_is_visible(store: Store, tmp_path: Path) -> None:
    add_mail(store, 1)
    add_mail(store, 2)
    store.writer.execute("INSERT INTO thread(id,title) VALUES(1,'시험')")
    store.writer.execute("INSERT INTO thread_member(mail_id,thread_id,link_basis) VALUES(1,1,'new')")
    store.writer.execute(
        "INSERT INTO thread_member(mail_id,thread_id,parent_mail_id,link_basis) VALUES(2,1,1,'in_reply_to')"
    )
    rid = save_sender_rule(default_config_store(), "robot@example.test", "excluded")
    classify, calls = classifier()
    triager = Triager(store.writer, classify)
    triager.triage(1)
    triager.triage(2)
    assert calls == []
    assert [current_state(store.writer, mid) for mid in (1, 2)] == ["excluded", "excluded"]
    store.writer.execute("UPDATE triage_result SET rule_id='sender_rule:@legacy.test' WHERE mail_id=2")
    delete_rule(default_config_store(), rid)
    with TestClient(
        create_app(Settings(data_dir=store.data_dir, web_dist=tmp_path / "none")),
        base_url="http://127.0.0.1:8765",
    ) as client:
        names = {item["id"]: item["rule_name"] for item in client.get("/api/excluded").json()["items"]}
        assert names == {1: "보낸 사람: robot@example.test", 2: "보낸 사람: @legacy.test"}


def test_facts_apply_recipient_cc_inline_attachment_and_folder_rules(store: Store) -> None:
    for mid in (1, 2):
        add_mail(store, mid, "me@example.test" if mid == 1 else "sender@example.test")
    conn = store.writer
    conn.execute("INSERT INTO source(id,kind) VALUES(1,'pst')")
    conn.execute("INSERT INTO folder(id,source_id,path,folder_key) VALUES(1,1,'Sent Items','sent')")
    conn.execute("INSERT INTO folder(id,source_id,path,folder_key) VALUES(2,1,'받은 편지함/프로젝트','in')")
    conn.executemany(
        "INSERT INTO mail_copy(mail_id,source_id,folder_id,copy_key,match_basis,first_seen_at,last_seen_at)"
        " VALUES(?,1,?,?,'new','now','now')",
        [(1, 1, "a"), (2, 2, "b")],
    )
    conn.execute(
        "INSERT INTO recipient(mail_id,seq,kind,name,address) VALUES(2,0,'cc','담당자','ME@example.test')"
    )
    conn.execute(
        "INSERT INTO attachment(mail_id,ordinal,filename,method,is_inline) VALUES(2,0,'logo.png','file',1)"
    )
    rule = UserRule(
        0,
        "참조와 폴더",
        True,
        0,
        (Condition("recipient", ("담당자",)), Condition("cc_me"), Condition("folder", ("프로젝트",))),
        (Condition("has_attachment"), Condition("to_me"), Condition("only_me")),
        "excluded",
    )
    save_rule(default_config_store(), rule)
    classify, calls = classifier()
    Triager(conn, classify).triage(2)
    assert calls == [] and current_state(conn, 2) == "excluded"
    conn.execute(
        "INSERT INTO attachment(mail_id,ordinal,filename,method,is_inline) VALUES(2,1,NULL,'file',0)"
    )
    Triager(conn, classify).triage(2, reapply=True)
    assert len(calls) == 1 and current_state(conn, 2) == "record_only"


def test_api_crud_validation_preview_reorder(store: Store, tmp_path: Path) -> None:
    for mid in range(1, 26):
        add_mail(store, mid)
    with TestClient(
        create_app(Settings(data_dir=store.data_dir, web_dist=tmp_path / "none")),
        base_url="http://127.0.0.1:8765",
    ) as c:
        rule = {"name": "알림", "conditions": [{"kind": "sender", "values": ["ROBOT@"]}], "state": "excluded"}
        assert c.post("/api/rules", json={**rule, "conditions": []}).status_code == 422
        assert (
            c.post(
                "/api/rules", json={**rule, "conditions": [{"kind": "sender", "values": ["x" * 201]}]}
            ).status_code
            == 422
        )
        preview = c.post("/api/rules/preview", json=rule).json()
        assert preview["count"] == 25 and len(preview["items"]) == 20
        assert preview["items"][0]["id"] == 25
        first = c.post("/api/rules", json=rule).json()["id"]
        second = c.post("/api/rules", json={**rule, "name": "둘째"}).json()["id"]
        assert c.post("/api/rules/reorder", json={"ids": [second, first]}).status_code == 200
        assert [r["id"] for r in c.get("/api/rules").json()["items"]] == [second, first]
        assert c.post("/api/rules/reorder", json={"ids": [first, first]}).status_code == 422
        assert c.put(f"/api/rules/{first}", json={**rule, "enabled": False}).status_code == 200
        assert c.get("/api/rules/apply-preview").json()["llm_count"] == 0
        assert c.delete(f"/api/rules/{second}").status_code == 200
        assert c.get("/api/rules/apply-preview").json()["llm_count"] == 25
        assert c.delete(f"/api/rules/{second}").status_code == 404
        assert c.put("/api/rules/999", json=rule).status_code == 404
        assert c.post("/api/rules/preview", json=rule).json()["count"] == 25


def test_reapply_job_latest_order_and_removed_rule_uses_llm(store: Store) -> None:
    from mailmgr.core.jobs import JobRunner, JobState
    from mailmgr.features.triage.service import TRIAGE, TriageJob

    for mid in range(1, 6):
        add_mail(store, mid)
    store.writer.execute("UPDATE mail SET sent_at='2026-01-01' WHERE id IN (1,3)")
    rid = save_rule(
        default_config_store(),
        UserRule(0, "전체 발신자", True, 0, (Condition("sender", ("robot@",)),), (), "excluded"),
    )
    classify, calls = classifier("indexed")
    runner = JobRunner(store, {TRIAGE: TriageJob(classify, batch_size=2)})
    assert runner.run(runner.submit(TRIAGE, {"reapply": True})) == JobState.DONE
    assert calls == []
    assert [r[0] for r in store.writer.execute("SELECT mail_id FROM triage_result ORDER BY id")] == [
        3,
        1,
        5,
        4,
        2,
    ]
    delete_rule(default_config_store(), rid)
    assert runner.run(runner.submit(TRIAGE, {"reapply": True})) == JobState.DONE
    assert len(calls) == 5
    assert all(current_state(store.writer, mid) == "indexed" for mid in range(1, 6))


def test_rules_build_changes_markdown_and_search_and_resumes(store: Store) -> None:
    from mailmgr.app.assembly import pin_embedding
    from mailmgr.app.build.worker import BuildWorker, enqueue, resume
    from mailmgr.core.jobs import GpuLease
    from mailmgr.features.ingestion.okf import OKF_RENDER, OkfRenderJob
    from mailmgr.features.search.service import INDEX, IndexJob
    from mailmgr.features.triage.service import TRIAGE, TriageJob

    from ..search.conftest import FakeEmbedding

    add_mail(store, 1)
    store.writer.execute("UPDATE mail SET created_at='2026-11-10T00:00:00Z'")
    store.writer.execute("UPDATE mail_body SET new_body_md='업무 문서 검토 결과와 예산 의견을 공유합니다.'")
    classify, calls = classifier("indexed")
    fake = FakeEmbedding()
    root = store.data_dir / "okf"

    def factory(s: Store, _: Settings) -> dict:
        return {
            TRIAGE: TriageJob(classify, batch_size=1),
            OKF_RENDER: OkfRenderJob(root, current_state),
            INDEX: IndexJob(fake, current_state, pin_embedding, GpuLease({"embedding": fake.unload})),
        }

    worker = BuildWorker(Settings(data_dir=store.data_dir), factory=factory)
    baseline = enqueue(store, "rules")
    assert worker.run_next(store)
    assert store.writer.execute("SELECT state FROM build WHERE id=?", (baseline,)).fetchone()[0] == "done"
    assert len(list(root.glob("mails/*/m-*.md"))) == 1
    assert store.writer.execute("SELECT COUNT(*) FROM index_source").fetchone()[0] == 1
    save_sender_rule(default_config_store(), "robot@example.test", "excluded")
    bid = enqueue(store, "rules")
    later = enqueue(store, "rules")
    worker.pause(bid)
    worker.run_next(store)
    assert store.writer.execute("SELECT state FROM build WHERE id=?", (bid,)).fetchone()[0] == "paused"
    worker.clear_pause(bid)
    resume(store, bid)
    worker.run_next(store)
    assert current_state(store.writer, 1) == "excluded"
    assert list(root.glob("mails/*/m-*.md")) == []
    assert store.writer.execute("SELECT COUNT(*) FROM index_source").fetchone()[0] == 0
    assert len(calls) == 1
    assert store.writer.execute("SELECT state FROM build WHERE id=?", (later,)).fetchone()[0] == "queued"
    assert worker.run_next(store)
    assert store.writer.execute("SELECT COUNT(*) FROM job_failure").fetchone()[0] == 0


def test_reapply_checkpoint_survives_job_restart(store: Store) -> None:
    from mailmgr.core.jobs import JobRunner, JobState
    from mailmgr.features.triage.service import TRIAGE, TriageJob

    for mid in range(1, 6):
        add_mail(store, mid)
    save_sender_rule(default_config_store(), "robot@example.test", "excluded")
    classify, calls = classifier()
    runner = JobRunner(store, {TRIAGE: TriageJob(classify, batch_size=2)})
    jid = runner.submit(TRIAGE, {"reapply": True})
    assert runner.run(jid, max_batches=1) == JobState.RUNNING
    runner = JobRunner(store, {TRIAGE: TriageJob(classify, batch_size=2)})
    assert runner.run(jid) == JobState.DONE
    assert calls == []
    assert [r[0] for r in store.writer.execute("SELECT mail_id FROM triage_result ORDER BY id")] == [
        5,
        4,
        3,
        2,
        1,
    ]


@pytest.mark.slow
def test_sample_rule_counts_and_state_equivalence(sample_store: Store) -> None:
    """가짜 분류기를 동일하게 써서 규칙 도입 전후의 호출·상태를 비교한다."""
    from time import perf_counter

    from mailmgr.core.jobs import JobRunner, JobState
    from mailmgr.features.triage.service import TRIAGE, TriageJob, preview_apply

    from .test_triage import NEWSLETTER, FakeLlm

    before_llm = FakeLlm()
    runner = JobRunner(sample_store, {TRIAGE: TriageJob(before_llm)})
    start = perf_counter()
    assert runner.run(runner.submit(TRIAGE)) == JobState.DONE
    before_seconds = perf_counter() - start
    before = {r[0]: r[1] for r in sample_store.writer.execute("SELECT mail_id,state FROM mail_status")}
    save_sender_rule(default_config_store(), NEWSLETTER, "excluded")
    expected = preview_apply(sample_store.writer)
    after_llm = FakeLlm()
    runner = JobRunner(sample_store, {TRIAGE: TriageJob(after_llm)})
    start = perf_counter()
    assert runner.run(runner.submit(TRIAGE, {"reapply": True})) == JobState.DONE
    after_seconds = perf_counter() - start
    after = {r[0]: r[1] for r in sample_store.writer.execute("SELECT mail_id,state FROM mail_status")}
    assert before == after
    assert len(after_llm.calls) == expected["llm_count"] == 0
    assert len(after_llm.calls) < len(before_llm.calls)
    assert sample_store.writer.execute("SELECT COUNT(*) FROM job_failure").fetchone()[0] == 0
    print(
        f"\n총 {len(after)}통 상태 동일, 가짜 LLM 호출 {len(before_llm.calls)} → {len(after_llm.calls)}, "
        f"판정 시간 {before_seconds:.3f} → {after_seconds:.3f}초"
    )
