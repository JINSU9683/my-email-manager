"""카드 문서는 AI층에만 쓰고 이벤트는 정규화 문서의 링크만 맞춘다."""

import json
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path

import pytest

from mailmgr.core.events import THREAD_INTERPRETED, publish
from mailmgr.core.jobs import JobRunner, JobState
from mailmgr.features.ingestion.okf import OKF_RENDER, OkfRenderJob, OkfWriter
from mailmgr.features.interpretation.okf import InterpretationWriter, ThreadCardWriter
from mailmgr.features.interpretation.recent import RECENT, RecentJob

from .test_thread_cards import Env


@pytest.fixture
def env(tmp_path: Path) -> Iterator[Env]:
    value = Env(tmp_path)
    try:
        yield value
    finally:
        value.store.close()


def writer(env: Env) -> ThreadCardWriter:
    return ThreadCardWriter(env.c, env.store.data_dir / "okf", env.state)


def test_card_document_has_summary_state_lines_items_and_mail_links(env: Env) -> None:
    env.add(1)
    env.response = json.dumps(
        {
            "summary": "합성 검토 일정이 확정되었다.",
            "state": "resolved",
            "state_basis": {"n": 1, "quote": "납기는 10월 15일로 확정합니다."},
            "mails": [{"n": 1, "line": "검토 일정 확인", "role": "decision"}],
            "decisions": [{"n": 1, "text": "납기 확정", "quote": "납기는 10월 15일로 확정합니다."}],
        }
    )
    env.make()
    cards = writer(env)
    cards.render(1)
    assert cards.relative(1) == "ai/threads/t-000001.md" and cards.exists(1)
    text = (cards.root / cards.relative(1)).read_text("utf-8")
    for expected in (
        "type: ThreadCard",
        "layer: ai",
        "합성 검토 일정이 확정되었다.",
        "종결",
        "검토 일정 확인",
        "decision",
        "납기 확정",
        "납기는 10월 15일로 확정합니다.",
        "../../mails/2026-01/m-000001.md",
    ):
        assert expected in text
    env.add(2)
    cards.render(1)
    assert "카드 이후 새 메일 1통" in (cards.root / cards.relative(1)).read_text("utf-8")


def test_thread_document_links_card_and_normalized_documents_hold_no_card_text(env: Env) -> None:
    env.add(1)
    env.make()
    writer(env).render(1)
    normalized = OkfWriter(
        env.c,
        env.store.data_dir / "okf",
        env.state,
        thread_card_exists=lambda c, tid: writer(env).exists(tid),
    )
    normalized.render([1])
    text = (normalized.root / "threads/t-000001.md").read_text("utf-8")
    assert "[스레드 카드](../ai/threads/t-000001.md)" in text
    for path in list(normalized.root.glob("mails/**/*.md")) + list(normalized.root.glob("threads/**/*.md")):
        assert env.card()["summary"] not in path.read_text("utf-8")


def test_thread_document_rerendered_on_thread_interpreted_event_and_link_dropped_when_card_gone(
    env: Env,
) -> None:
    env.add(1)
    root = env.store.data_dir / "okf"
    job = OkfRenderJob(
        root, triage_state=env.state, thread_card_exists=lambda c, tid: writer(env).exists(tid), batch_size=1
    )
    OkfWriter(env.c, root, env.state).render([1])
    env.make()
    writer(env).render(1)
    runner = JobRunner(env.store, {OKF_RENDER: job})
    assert runner.run(runner.submit(OKF_RENDER)) == JobState.DONE
    assert "스레드 카드" in (root / "threads/t-000001.md").read_text("utf-8")
    env.c.execute("DELETE FROM thread_card")
    publish(env.c, THREAD_INTERPRETED, {"thread_id": 1})
    publish(env.c, THREAD_INTERPRETED, {"thread_id": 999})
    assert runner.run(runner.submit(OKF_RENDER)) == JobState.DONE
    assert "스레드 카드" not in (root / "threads/t-000001.md").read_text("utf-8")


def test_card_document_pruned_when_card_deleted_and_rewritten_without_llm_when_missing(env: Env) -> None:
    env.add(1)
    env.make()
    root = env.store.data_dir / "okf"
    job = RecentJob(env.store.blobs, root, env.state, None, clock=lambda: datetime(2026, 1, 1, 12))
    runner = JobRunner(env.store, {RECENT: job})
    assert runner.run(runner.submit(RECENT)) == JobState.DONE
    cards = writer(env)
    assert cards.exists(1)
    target = root / cards.relative(1)
    original = target.read_bytes()
    target.unlink()
    assert runner.run(runner.submit(RECENT)) == JobState.DONE
    assert target.read_bytes() == original and len(env.calls) == 1
    env.c.execute("DELETE FROM thread_card")
    assert runner.run(runner.submit(RECENT)) == JobState.DONE
    assert not target.exists()
    payloads = [
        json.loads(r[0]) for r in env.c.execute("SELECT payload FROM event WHERE type='thread.interpreted'")
    ]
    assert payloads.count({"thread_id": 1}) >= 3


def test_card_deleted_when_no_indexed_member_remains(env: Env) -> None:
    env.add(1)
    env.make()
    writer(env).render(1)
    env.states[1] = "excluded"
    job = RecentJob(
        env.store.blobs, env.store.data_dir / "okf", env.state, None, clock=lambda: datetime(2026, 1, 1, 12)
    )
    runner = JobRunner(env.store, {RECENT: job})
    assert runner.run(runner.submit(RECENT)) == JobState.DONE
    assert env.card() is None and not (writer(env).root / writer(env).relative(1)).exists()
    assert len(env.calls) == 1


def test_ai_index_links_card_list_and_is_stable_across_runs(env: Env) -> None:
    env.add(1)
    env.make()
    cards = writer(env)
    cards.render(1)
    mails = InterpretationWriter(env.c, cards.root, env.state)
    mails.indexes()
    assert "[스레드 카드](threads/index.md)" in (cards.root / "ai/index.md").read_text("utf-8")
    before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in cards.root.rglob("*.md")}
    cards.indexes()
    mails.indexes()
    assert before == {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in cards.root.rglob("*.md")}


def test_late_start_mail_keeps_thread_id_and_card(env: Env) -> None:
    """회신이 먼저 스레드와 카드를 받은 뒤 뿌리 메일이 늦게 들어와도 스레드 번호와 카드는 그대로다.
    카드는 구성원 변화로 다시 만들 대상이 될 뿐 옛 번호로 지워지지 않는다(스레드 병합 설계 "원래 소속과
    관리용 소속", 2026-12-09 v1.4.0 G2: 번호가 바뀌면 그 번호를 대표로 둔 병합이 갈린다)."""
    from mailmgr.features.ingestion.normalize import Normalizer

    env.add(1)
    env.c.execute(
        "UPDATE mail SET internet_message_id='<reply@example.test>',"
        "in_reply_to='<root@example.test>' WHERE id=1"
    )
    env.make()
    writer(env).render(1)
    env.add(2, 2)
    env.c.execute("DELETE FROM thread_member WHERE mail_id=2")
    env.c.execute("DELETE FROM thread WHERE id=2")
    env.c.execute("UPDATE mail SET sent_at='2025-12-30',internet_message_id='<root@example.test>' WHERE id=2")
    Normalizer(env.c, env.store.blobs).rebuild_threads(
        env.c.execute("SELECT * FROM mail WHERE id=2").fetchone()
    )
    members = env.c.execute("SELECT mail_id, thread_id FROM thread_member ORDER BY mail_id").fetchall()
    assert [tuple(r) for r in members] == [(1, 1), (2, 1)]
    assert env.card(1) is not None
    cards = writer(env)
    assert cards.prune() == []
    assert cards.exists(1)


def test_renormalize_with_same_start_mail_keeps_thread_id_and_card(env: Env) -> None:
    from mailmgr.features.ingestion.normalize import Normalizer

    env.add(1)
    env.c.execute("UPDATE mail SET internet_message_id='synthetic@example.test'")
    normalizer = Normalizer(env.c, env.store.blobs)
    normalizer.rebuild_threads(env.c.execute("SELECT * FROM mail WHERE id=1").fetchone())
    tid = env.c.execute("SELECT thread_id FROM thread_member WHERE mail_id=1").fetchone()[0]
    env.make(tid)
    before = dict(env.card(tid))
    normalizer.rebuild_threads(env.c.execute("SELECT * FROM mail WHERE id=1").fetchone())
    assert env.c.execute("SELECT thread_id FROM thread_member WHERE mail_id=1").fetchone()[0] == tid
    assert dict(env.card(tid)) == before


def test_record_only_mails_get_no_documents_and_their_threads_disappear(env: Env) -> None:
    # 2026-12-05: 탐색은 카드 있는 스레드만 봐야 한다. 카드는 등재 메일이 있는 스레드에만 있다.
    env.add(1, 1)
    env.add(2, 1, parent=1)
    env.add(3, 2)
    env.states.update({2: "record_only", 3: "record_only"})
    env.c.execute("UPDATE thread SET last_at='2026-01-03T09:00:00+09:00'")
    root = env.store.data_dir / "okf"
    OkfWriter(env.c, root, env.state).render([1, 2, 3])
    mails = sorted(p.name for p in root.glob("mails/*/m-*.md"))
    assert mails == ["m-000001.md"]
    assert (root / "threads/t-000001.md").is_file()
    assert not (root / "threads/t-000002.md").exists()
    thread = (root / "threads/t-000001.md").read_text("utf-8")
    assert "m-000001.md" in thread and "m-000002.md" not in thread
    months = "".join(p.read_text("utf-8") for p in root.glob("threads/????-??.md"))
    assert "t-000001" in months and "t-000002" not in months
    # 이미 만든 문서는 기록 전용이 되면 지운다.
    env.states[1] = "record_only"
    OkfWriter(env.c, root, env.state).render([1])
    assert not list(root.glob("mails/*/m-*.md")) and not (root / "threads/t-000001.md").exists()


def test_record_only_mail_interpretation_document_is_not_written(env: Env) -> None:
    env.add(1)
    env.c.execute(
        "INSERT INTO mail_interpretation(mail_id,status,summary,summary_method,model,input_hash)"
        " VALUES (1,'done','합성 요약','llm','m','h')"
    )
    root = env.store.data_dir / "okf"
    interpretation = InterpretationWriter(env.c, root, env.state)
    interpretation.render(1)
    assert interpretation.exists(1)
    env.states[1] = "record_only"
    interpretation.render(1)
    assert not interpretation.exists(1)
