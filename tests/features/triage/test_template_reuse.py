from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest

from mailmgr.app.assembly import open_store
from mailmgr.core.config import default_config_store
from mailmgr.core.store import Store
from mailmgr.features.triage.domain.rules import MailFacts, template_key
from mailmgr.features.triage.service import Classifier, Triager, auto_excluded_since, set_override


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    s = open_store(tmp_path / "data")
    yield s
    s.close()


def add_mail(store: Store, mid: int, sender: str = "robot@example.test", title: str | None = None) -> None:
    store.writer.execute(
        "INSERT INTO mail(id,sender_address,subject,created_at) VALUES (?,?,?,'now')",
        (mid, sender, title or f"일일 시스템 현황 2026-11-{mid:02d}"),
    )
    # 판정은 정규화 뒤에 돈다. 스레드 대화 판단은 정규화된 메일만 근거로 쓴다(물결 적재).
    store.writer.execute(
        "INSERT INTO mail_body(mail_id,body_source,new_body_md,normalizer_version) VALUES (?,'plain','',2)",
        (mid,),
    )


def classifier(state: str = "record_only", confidence: float = 0.99) -> tuple[Classifier, list[MailFacts]]:
    calls: list[MailFacts] = []

    def classify(conn: object, facts: MailFacts) -> tuple[str, None]:
        calls.append(facts)
        return json.dumps({"state": state, "confidence": confidence, "reason": "자동 알림"}), None

    return classify, calls


@pytest.mark.parametrize("state", ["record_only", "excluded"])
def test_reuse_survives_job_restart_and_preserves_provenance(store: Store, state: str) -> None:
    classify, calls = classifier(state)
    add_mail(store, 1)
    add_mail(store, 2, "ROBOT@example.test")
    Triager(store.writer, classify).triage(1)
    source = store.writer.execute("SELECT id FROM triage_result").fetchone()[0]
    triager = Triager(store.writer, classify)
    triager.triage(2)
    triager.triage(2)
    assert len(calls) == 1
    row = store.writer.execute("SELECT * FROM triage_result WHERE mail_id=2").fetchone()
    assert (row["state"], row["decided_by"], row["rule_id"], row["ai_run_id"]) == (
        state,
        "llm",
        f"template_reuse:{source}",
        None,
    )
    assert (row["confidence"], row["reason"]) == (0.99, "자동 알림")
    if state == "excluded":
        assert auto_excluded_since(store.writer, None) == [1, 2]


@pytest.mark.parametrize("state,confidence", [("indexed", 0.99), ("record_only", 0.94), ("excluded", 0.3)])
def test_business_or_uncertain_verdict_is_not_reused(store: Store, state: str, confidence: float) -> None:
    classify, calls = classifier(state, confidence)
    t = Triager(store.writer, classify)
    for mid in (1, 2):
        add_mail(store, mid)
        t.triage(mid)
    assert len(calls) == 2


@pytest.mark.parametrize(
    "change", ["sender", "title", "override", "conflict", "source_gone", "source_changed"]
)
def test_different_or_changed_source_requires_fresh_verdict(store: Store, change: str) -> None:
    classify, calls = classifier()
    t = Triager(store.writer, classify)
    add_mail(store, 1)
    t.triage(1)
    if change == "override":
        set_override(store.writer, 1, "indexed")
    elif change == "conflict":
        add_mail(store, 3)
        store.writer.execute(
            "INSERT INTO triage_result(mail_id,state,decided_by,confidence,decided_at)"
            " VALUES(3,'excluded','llm',0.99,'now')"
        )
        t = Triager(store.writer, classify)
    elif change == "source_gone":
        store.writer.execute("DELETE FROM triage_result WHERE mail_id=1")
    elif change == "source_changed":
        store.writer.execute("UPDATE mail SET subject='다른 안내' WHERE id=1")
    add_mail(
        store,
        2,
        "other@example.test" if change == "sender" else "robot@example.test",
        "새 정책 공지 2026-11-02" if change == "title" else None,
    )
    t.triage(2)
    assert len(calls) == 2


def test_sender_rule_precedes_reuse(store: Store) -> None:
    classify, calls = classifier()
    t = Triager(store.writer, classify)
    add_mail(store, 1)
    t.triage(1)
    add_mail(store, 2)
    from mailmgr.features.triage.user_rules import save_sender_rule

    save_sender_rule(default_config_store(), "robot@example.test", "indexed")
    t.triage(2)
    assert len(calls) == 1
    assert store.writer.execute("SELECT state FROM mail_status WHERE mail_id=2").fetchone()[0] == "indexed"


def test_reused_result_does_not_become_a_new_source(store: Store) -> None:
    classify, calls = classifier()
    t = Triager(store.writer, classify)
    for mid in (1, 2):
        add_mail(store, mid)
        t.triage(mid)
    store.writer.execute("DELETE FROM triage_result WHERE mail_id=1")
    add_mail(store, 3)
    Triager(store.writer, classify).triage(3)
    assert len(calls) == 2


def test_rolled_back_source_is_not_reused(store: Store) -> None:
    classify, calls = classifier()
    t = Triager(store.writer, classify)
    add_mail(store, 1)
    add_mail(store, 2)
    store.writer.execute("SAVEPOINT failed_item")
    t.triage(1)
    store.writer.execute("ROLLBACK TO failed_item")
    store.writer.execute("RELEASE failed_item")
    t.triage(2)
    assert len(calls) == 2


def test_reused_automatic_verdict_is_upgraded_when_human_reply_arrives(store: Store) -> None:
    classify, calls = classifier("excluded")
    t = Triager(store.writer, classify)
    for mid in (1, 2):
        add_mail(store, mid)
        t.triage(mid)
    store.writer.execute("INSERT INTO thread(id,title) VALUES(1,'시스템 문의')")
    store.writer.execute("INSERT INTO thread_member(mail_id,thread_id,link_basis) VALUES(2,1,'new')")
    add_mail(store, 3, "human@example.test", "Re: 시스템 문의")
    store.writer.execute(
        "INSERT INTO thread_member(mail_id,thread_id,parent_mail_id,link_basis) VALUES(3,1,2,'in_reply_to')"
    )
    t.triage(3)
    row = store.writer.execute("SELECT state,source FROM mail_status WHERE mail_id=2").fetchone()
    assert tuple(row) == ("indexed", "thread_inherit")
    assert len(calls) == 1


def test_template_key_masks_numeric_dates_without_erasing_topic() -> None:
    assert template_key(" A@B.test ", "시스템 점검 2026년 11월 1일") == template_key(
        "a@b.test", "시스템 점검 2027년 2월 12일"
    )
    assert template_key("a@b.test", "점검 123") != template_key("a@b.test", "장애 123")
    assert template_key("", "시스템 점검") is None
    assert template_key("a@b.test", "2026-11-01") is None
