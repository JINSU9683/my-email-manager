from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from mailmgr.core.config import default_config_store
from mailmgr.core.jobs import JobRunner, JobState
from mailmgr.core.store import Store
from mailmgr.features.ingestion.okf import OKF_RENDER, OkfRenderJob
from mailmgr.features.triage.domain.rules import MailFacts
from mailmgr.features.triage.service import (
    TRIAGE,
    TriageJob,
    answer_request,
    current_state,
    set_override,
    suggested_choice,
    surface_requests,
)

from ..ingestion.conftest import GROUND_TRUTH

OWNER = "jihoon.park@voltmobility.example"
NEWSLETTER = "newsletter@evpt-weekly.example"


class FakeLlm:
    """보낸 사람 주소로 답을 정하는 가짜 분류기. 호출한 메일을 센다."""

    def __init__(self, answers: dict[str, tuple[str, float]] | None = None, fail: bool = False) -> None:
        self.answers = answers or {NEWSLETTER: ("excluded", 0.9)}
        self.fail = fail
        self.calls: list[str] = []

    def __call__(self, conn: sqlite3.Connection, facts: MailFacts) -> tuple[str, int | None]:
        self.calls.append(facts.sender_address or "")
        if self.fail:
            raise RuntimeError("모델 연결 실패")
        state, conf = self.answers.get((facts.sender_address or "").lower(), ("indexed", 0.9))
        return json.dumps({"state": state, "confidence": conf, "reason": "시험"}), None


def _q(store: Store, sql: str, args: tuple[object, ...] = ()) -> list[sqlite3.Row]:
    return store.writer.execute(sql, args).fetchall()


def _triage(store: Store, llm: FakeLlm) -> None:
    runner = JobRunner(store, {TRIAGE: TriageJob(llm)})
    assert runner.run(runner.submit(TRIAGE)) == JobState.DONE


def _gt() -> dict[str, dict[str, object]]:
    if not GROUND_TRUTH.exists():
        pytest.skip("ground truth 없음")
    return {
        m["internet_message_id"].lower(): m for m in json.loads(GROUND_TRUTH.read_text("utf-8"))["messages"]
    }


@pytest.mark.slow
def test_rules_inheritance_and_llm_on_sample(sample_store: Store) -> None:
    llm = FakeLlm()
    _triage(sample_store, llm)
    assert _q(sample_store, "SELECT COUNT(*) FROM job_failure")[0][0] == 0
    rows = _q(
        sample_store,
        "SELECT m.id, m.internet_message_id, m.sender_address, m.is_restored, s.state, s.source,"
        " (SELECT rule_id FROM triage_result t WHERE t.mail_id = m.id ORDER BY id DESC LIMIT 1) AS rule_id"
        " FROM mail m JOIN mail_status s ON s.mail_id = m.id",
    )
    assert all(r["state"] is not None for r in rows)
    real = [r for r in rows if not r["is_restored"]]
    owner = [r for r in real if r["sender_address"].lower() == OWNER]
    assert owner and all((r["state"], r["rule_id"]) == ("indexed", "owner") for r in owner)
    noreply = [r for r in real if "noreply" in r["sender_address"]]
    assert noreply and all((r["state"], r["rule_id"]) == ("record_only", "noreply") for r in noreply)
    # LLM은 규칙·스레드 상속으로 정해지지 않은 메일에만 부른다
    assert len(llm.calls) == sum(1 for r in real if r["source"] in ("llm", "default"))
    assert len(llm.calls) < 70
    # LLM이 제외를 고르면 바로 적용한다(다음 날 알림으로 알린다). 확신이 낮을 때만 묻는다.
    news = [r for r in real if r["sender_address"] == NEWSLETTER]
    assert news and all((r["state"], r["source"]) == ("excluded", "llm") for r in news)
    assert {r["id"] for r in rows if r["state"] == "excluded"} == {r["id"] for r in news}
    assert _q(sample_store, "SELECT COUNT(*) FROM decision_request")[0][0] == 0

    gt = _gt()
    state = {r["internet_message_id"].lower(): r["state"] for r in real}
    # 사용자가 회신한 스레드는 모두 등재다
    by_thread: dict[str, list[dict[str, object]]] = {}
    for m in gt.values():
        by_thread.setdefault(str(m["thread_id"]), []).append(m)
    for msgs in by_thread.values():
        if any(m["from_owner"] for m in msgs):
            assert all(state[str(m["internet_message_id"]).lower()] == "indexed" for m in msgs)


@pytest.mark.slow
def test_retriage_is_idempotent_and_calls_llm_once(sample_store: Store) -> None:
    _triage(sample_store, FakeLlm())
    results = _q(sample_store, "SELECT COUNT(*) FROM triage_result")[0][0]
    with sample_store.batch() as conn:
        conn.execute("DELETE FROM event_cursor WHERE subscriber = 'triage'")
    again = FakeLlm()
    _triage(sample_store, again)
    assert again.calls == []
    assert _q(sample_store, "SELECT COUNT(*) FROM triage_result")[0][0] == results


@pytest.mark.slow
def test_sender_rule_decides_without_llm(sample_store: Store) -> None:
    from mailmgr.features.triage.user_rules import save_sender_rule

    with sample_store.batch():
        save_sender_rule(default_config_store(), "@evpt-weekly.example", "excluded")
    llm = FakeLlm()
    _triage(sample_store, llm)
    assert NEWSLETTER not in llm.calls
    states = _q(
        sample_store,
        "SELECT s.state FROM mail m JOIN mail_status s ON s.mail_id = m.id WHERE sender_address = ?",
        (NEWSLETTER,),
    )
    assert states and all(r[0] == "excluded" for r in states)


@pytest.mark.slow
def test_daily_limit_and_expiry(sample_store: Store) -> None:
    _triage(sample_store, FakeLlm())
    # 보낸 사람 15명의 판단 요청을 만든다(기본값 기록 전용)
    mails = _q(sample_store, "SELECT id FROM mail WHERE is_restored = 0 ORDER BY id LIMIT 15")
    with sample_store.batch() as conn:
        conn.execute("DELETE FROM decision_request_mail")
        conn.execute("DELETE FROM decision_request")
        for n, (mid,) in enumerate(mails):
            cur = conn.execute(
                "INSERT INTO decision_request (kind, group_key, title, default_state, created_at)"
                " VALUES ('triage_sender', ?, '?', 'record_only', 'x')",
                (f"s{n}@example.test",),
            )
            conn.execute(
                "INSERT INTO decision_request_mail (request_id, mail_id) VALUES (?, ?)", (cur.lastrowid, mid)
            )
            conn.execute(
                "INSERT INTO triage_result (mail_id, state, decided_by, rule_id, decided_at)"
                " VALUES (?, 'record_only', 'default', 'llm_excluded', 'x')",
                (mid,),
            )
    total = 15
    day1 = datetime(2026, 11, 9, 0, 30, tzinfo=UTC)  # 한국 시각 09:30
    with sample_store.batch() as conn:
        assert surface_requests(conn, day1) == 10
        assert surface_requests(conn, day1 + timedelta(hours=3)) == 0  # 같은 날은 더 보여 주지 않는다
        assert surface_requests(conn, day1 + timedelta(days=1)) == min(10, total - 10)
        surface_requests(conn, day1 + timedelta(days=7, minutes=1))
    expired = _q(sample_store, "SELECT id FROM decision_request WHERE status = 'expired'")
    assert len(expired) == 10
    # 만료돼도 기본값(기록 전용)이 남는다
    mails = _q(
        sample_store,
        "SELECT s.state FROM decision_request_mail rm JOIN mail_status s ON s.mail_id = rm.mail_id"
        " WHERE rm.request_id = ?",
        (expired[0][0],),
    )
    assert mails and all(r[0] == "record_only" for r in mails)


@pytest.mark.slow
def test_unsure_exclusion_asks_and_answer_with_rule_survives_rebuild(sample_store: Store) -> None:
    _triage(sample_store, FakeLlm({NEWSLETTER: ("excluded", 0.3)}))  # 확신이 낮은 제외 후보는 묻는다
    req_rows = _q(sample_store, "SELECT * FROM decision_request")
    assert len(req_rows) == 1 and req_rows[0]["default_state"] == "record_only"
    news_states = _q(
        sample_store,
        "SELECT s.state FROM mail m JOIN mail_status s ON s.mail_id = m.id WHERE m.sender_address = ?",
        (NEWSLETTER,),
    )
    assert news_states and all(r[0] == "record_only" for r in news_states)  # 응답 전에는 기본값
    req = _q(sample_store, "SELECT id FROM decision_request")[0][0]
    some = _q(sample_store, "SELECT id FROM mail WHERE sender_address LIKE '%it-helpdesk%' LIMIT 1")[0][0]
    with sample_store.batch() as conn:
        answer_request(conn, req, "excluded", make_rule=True)
        set_override(conn, some, "excluded")
    news = [r[0] for r in _q(sample_store, "SELECT id FROM mail WHERE sender_address = ?", (NEWSLETTER,))]
    assert all(current_state(sample_store.writer, i) == "excluded" for i in news)
    from mailmgr.features.triage.user_rules import load_rules

    saved = load_rules(default_config_store())
    assert saved[0].conditions[0].values == (NEWSLETTER,)
    assert saved[0].state == "excluded"
    assert _q(sample_store, "SELECT COUNT(*) FROM sender_rule")[0][0] == 0
    triaged = _q(sample_store, "SELECT payload FROM event WHERE type = 'mail.triaged'")
    assert {json.loads(p[0])["mail_id"] for p in triaged} >= {*news, some}
    assert suggested_choice(sample_store.writer, NEWSLETTER) == "excluded"

    # AI층 판정을 비우고 다시 판정해도 사용자 입력에서 나온 상태는 그대로다
    with sample_store.batch() as conn:
        conn.execute("DELETE FROM triage_result")
        conn.execute("DELETE FROM event_cursor WHERE subscriber = 'triage'")
    llm = FakeLlm()
    _triage(sample_store, llm)
    assert NEWSLETTER not in llm.calls  # 규칙이 먼저다
    assert all(current_state(sample_store.writer, i) == "excluded" for i in [*news, some])


@pytest.mark.slow
def test_exclusion_box_restore_rebuilds_markdown(sample_store: Store, tmp_path: Path) -> None:
    _triage(sample_store, FakeLlm())
    okf = tmp_path / "okf"

    def render() -> None:
        runner = JobRunner(sample_store, {OKF_RENDER: OkfRenderJob(okf, triage_state=current_state)})
        assert runner.run(runner.submit(OKF_RENDER)) == JobState.DONE

    render()
    docs = {p.name for p in okf.rglob("m-*.md")}
    mail_id = _q(sample_store, "SELECT id FROM mail WHERE is_restored = 0 ORDER BY id LIMIT 1")[0][0]
    name = f"m-{mail_id:06d}.md"
    assert name in docs
    assert "triage: indexed" in next(okf.rglob(name)).read_text("utf-8") or "triage: record_only" in next(
        okf.rglob(name)
    ).read_text("utf-8")
    with sample_store.batch() as conn:
        set_override(conn, mail_id, "excluded")
    render()
    assert not list(okf.rglob(name))
    with sample_store.batch() as conn:
        set_override(conn, mail_id, "indexed")
    render()
    assert "triage: indexed" in next(okf.rglob(name)).read_text("utf-8")


@pytest.mark.slow
def test_llm_failure_defaults_to_indexed_and_retries(sample_store: Store) -> None:
    broken = FakeLlm(fail=True)
    runner = JobRunner(sample_store, {TRIAGE: TriageJob(broken)})
    runner.run(runner.submit(TRIAGE))
    failed = _q(sample_store, "SELECT COUNT(*) FROM job_failure WHERE stage = 'triage'")[0][0]
    assert failed == len(broken.calls) > 0
    defaults = _q(sample_store, "SELECT mail_id FROM triage_result WHERE rule_id = 'llm_failed'")
    assert len(defaults) == failed
    assert all(current_state(sample_store.writer, r[0]) == "indexed" for r in defaults)
    # 다음 정규화 이벤트 때 다시 판정한다
    with sample_store.batch() as conn:
        conn.execute("DELETE FROM event_cursor WHERE subscriber = 'triage'")
    ok = FakeLlm()
    _triage(sample_store, ok)
    assert len(ok.calls) == failed


@pytest.mark.slow
def test_morning_notice_reports_auto_exclusions_once(sample_store: Store, tmp_path: Path) -> None:
    from mailmgr.app.assembly import notify_decisions
    from mailmgr.app.config import Settings

    _triage(sample_store, FakeLlm())
    news = _q(sample_store, "SELECT COUNT(*) FROM mail WHERE sender_address = ?", (NEWSLETTER,))[0][0]
    shown: list[tuple[str, str, str]] = []

    def toast(title: str, body: str, url: str) -> bool:
        shown.append((title, body, url))
        return True

    settings = Settings(data_dir=sample_store.data_dir)
    assert notify_decisions(sample_store, settings, toast=toast) == (0, news)
    assert f"자동 제외된 메일 {news}통" in shown[0][1] and shown[0][2].endswith("#excluded")
    # 한 번 알린 자동 제외는 다음 알림에 다시 세지 않는다
    assert notify_decisions(sample_store, settings, toast=toast) == (0, 0)
    assert len(shown) == 1
