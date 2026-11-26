from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import date
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from mailmgr.app.assembly import notify_decisions, open_store
from mailmgr.app.config import Settings
from mailmgr.app.server import create_app
from mailmgr.core.config.start_date import save_start_date
from mailmgr.core.events import MAIL_NORMALIZED, publish
from mailmgr.core.jobs import JobRunner, JobState
from mailmgr.core.store import Store
from mailmgr.features.triage.domain.rules import MailFacts
from mailmgr.features.triage.service import TRIAGE, TriageJob, answer_request, current_state


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    store = open_store(tmp_path / "data")
    yield store
    store.close()


def add_mail(store: Store, mid: int, *, parent: int | None = None) -> None:
    with store.batch() as conn:
        conn.execute(
            "INSERT INTO mail(id,subject,sender_address,created_at) VALUES (?,?,'sender@example.test','now')",
            (mid, f"질문 {mid}"),
        )
        conn.execute(
            "INSERT INTO mail_body(mail_id,body_source,new_body_md,normalizer_version)"
            " VALUES (?,'plain','확인했습니다.',1)",
            (mid,),
        )
        conn.execute("INSERT OR IGNORE INTO thread(id,title) VALUES (1,'업무 대화')")
        conn.execute(
            "INSERT INTO thread_member(mail_id,thread_id,parent_mail_id,link_basis) VALUES (?,1,?,?)",
            (mid, parent, "in_reply_to" if parent else "new"),
        )
        publish(conn, MAIL_NORMALIZED, {"mail_id": mid})


def classify(store: Store, state: str, confidence: float) -> list[MailFacts]:
    calls: list[MailFacts] = []

    def llm(conn: object, facts: MailFacts) -> tuple[str, None]:
        calls.append(facts)
        return json.dumps({"state": state, "confidence": confidence, "reason": "합성 시험 이유"}), None

    runner = JobRunner(store, {TRIAGE: TriageJob(llm)})
    assert runner.run(runner.submit(TRIAGE)) == JobState.DONE
    return calls


def test_new_short_reply_inherits_without_llm(store: Store) -> None:
    """등재 수용 기준: 등재된 스레드에 짧은 회신이 오면 LLM 없이 등재된다."""
    add_mail(store, 1)
    assert len(classify(store, "indexed", 0.9)) == 1
    add_mail(store, 2, parent=1)
    assert classify(store, "excluded", 0.99) == []
    row = store.writer.execute("SELECT state,decided_by FROM triage_result WHERE mail_id=2").fetchone()
    assert tuple(row) == ("indexed", "thread_inherit")


def test_ambiguous_mail_appears_in_decisions_with_indexed_default(store: Store, tmp_path: Path) -> None:
    """등재 수용 기준: 애매한 메일은 판단함에 나타나며 응답 전까지 등재된다."""
    add_mail(store, 1)
    assert len(classify(store, "record_only", 0.3)) == 1
    assert current_state(store.writer, 1) == "indexed"
    with TestClient(
        create_app(Settings(data_dir=store.data_dir, web_dist=tmp_path / "no-web")),
        base_url="http://127.0.0.1:8765",
    ) as client:
        items = client.get("/api/decisions").json()["items"]
        assert len(items) == 1
        assert items[0]["default_state"] == "indexed"
        assert [m["id"] for m in items[0]["mails"]] == [1]


def test_auto_excluded_mail_shows_recent_and_reason(store: Store, tmp_path: Path) -> None:
    """등재 수용 기준: 자동 제외 메일은 제외함에 새로 표시와 판정 이유가 보인다."""
    add_mail(store, 1)
    classify(store, "excluded", 0.99)
    with TestClient(
        create_app(Settings(data_dir=store.data_dir, web_dist=tmp_path / "no-web")),
        base_url="http://127.0.0.1:8765",
    ) as client:
        items = client.get("/api/excluded").json()["items"]
        assert len(items) == 1
        assert items[0]["id"] == 1 and items[0]["recent"] is True
        assert items[0]["source"] == "llm" and items[0]["reason"] == "합성 시험 이유"


@pytest.mark.parametrize("choice", ["indexed", "record_only", "excluded", "other"])
def test_answer_without_sender_rule_survives_ai_rebuild(store: Store, choice: str) -> None:
    """판단 요청 수용 기준: 판단 응답은 AI층을 다시 만들어도 사용자 입력으로 남는다."""
    add_mail(store, 1)
    classify(store, "record_only", 0.3)
    rid = store.writer.execute("SELECT id FROM decision_request").fetchone()[0]
    with store.batch() as conn:
        answer_request(conn, rid, choice, note="영구 보관할 사용자 답변", make_rule=False)
    before = tuple(store.writer.execute("SELECT * FROM decision_answer").fetchone())
    with store.batch() as conn:
        for table in (
            "file_relation",
            "mail_interpretation",
            "image_text",
            "attachment_interpretation",
            "triage_result",
        ):
            conn.execute(f"DELETE FROM {table}")  # noqa: S608 - 고정된 AI층 표 목록
        conn.execute("DELETE FROM event_cursor WHERE subscriber='triage'")
    classify(store, "record_only", 0.3)
    assert tuple(store.writer.execute("SELECT * FROM decision_answer").fetchone()) == before
    assert store.writer.execute("SELECT COUNT(*) FROM sender_rule").fetchone()[0] == 0
    assert current_state(store.writer, 1) == ("indexed" if choice == "other" else choice)


def test_decision_notification_never_connects_to_mailbox(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """판단 요청 수용 기준: 판단 알림은 사용자 메일함에 메일을 만들지 않는다."""
    from mailmgr.core.outlook import OutlookSession

    def forbidden(*args: object, **kwargs: object) -> None:
        pytest.fail("판단 요청/알림은 Outlook에 연결하면 안 된다")

    monkeypatch.setattr(OutlookSession, "attach", forbidden)
    monkeypatch.setattr(OutlookSession, "launch", forbidden)
    monkeypatch.setattr(OutlookSession, "_connect", forbidden)
    add_mail(store, 1)
    classify(store, "record_only", 0.3)
    shown: list[tuple[str, str, str]] = []

    def toast(title: str, body: str, url: str) -> bool:
        shown.append((title, body, url))
        return True

    assert notify_decisions(store, Settings(data_dir=store.data_dir), toast=toast) == (1, 0)
    assert len(shown) == 1 and shown[0][2].endswith("#decisions")
    assert store.writer.execute("SELECT COUNT(*) FROM mail").fetchone()[0] == 1


@pytest.mark.parametrize(
    ("state", "confidence", "path"),
    [("excluded", 0.99, "/api/excluded"), ("record_only", 0.3, "/api/decisions")],
)
def test_decision_and_excluded_lists_hide_mails_before_start(
    store: Store, tmp_path: Path, state: str, confidence: float, path: str
) -> None:
    """가져오기 시작일: 판단함·제외함도 기간 밖 메일(여기서는 날짜 없는 메일)을 숨긴다."""
    add_mail(store, 1)
    classify(store, state, confidence)
    save_start_date(store.config, date(2025, 1, 1))
    with TestClient(
        create_app(Settings(data_dir=store.data_dir, web_dist=tmp_path / "no-web")),
        base_url="http://127.0.0.1:8765",
    ) as client:
        assert client.get(path).json()["items"] == []
