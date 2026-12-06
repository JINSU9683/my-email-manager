"""이슈 카드 표(마이그레이션 8)의 연쇄 삭제와 옛 카드 작업의 형식 판 2 보호를 검증한다."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from mailmgr.app.assembly import open_store
from mailmgr.core.jobs import JobRunner, JobState
from mailmgr.core.store import Store
from mailmgr.features.interpretation import thread_cards as tc
from mailmgr.features.interpretation.recent import RECENT

from .test_thread_cards import Env, recent_runner


def _seed_issue_card(store: Store, thread_id: int = 1, mail_id: int = 11) -> None:
    conn = store.writer
    conn.execute("INSERT OR IGNORE INTO thread(id,title) VALUES (?,'합성 이슈 스레드')", (thread_id,))
    conn.execute(
        "INSERT INTO thread_card(thread_id,status,method,summary,state,input_hash,format,mail_count,"
        "created_at) VALUES (?,'done','llm','합성 이슈 요약','open','h2',2,1,'2026-01-01T00:00:00Z')",
        (thread_id,),
    )
    conn.execute(
        "INSERT INTO thread_card_mail(thread_id,mail_id,line,role,body_hash,file_hash)"
        " VALUES (?,?,'합성 한 줄','request','bh','fh')",
        (thread_id, mail_id),
    )
    conn.execute(
        "INSERT INTO thread_card_issue(thread_id,no,title,status,judgment,mail_id,quote,"
        "opened_mail_id,updated_at)"
        " VALUES (?,1,'이슈 하나','open','진행 중이다.',?,'합성 근거 문장입니다.',?,'2026-01-01T00:00:00Z')",
        (thread_id, mail_id, mail_id),
    )
    conn.execute(
        "INSERT INTO thread_card_issue(thread_id,no,title,status,judgment,mail_id,quote,"
        "opened_mail_id,updated_at)"
        " VALUES (?,2,'이슈 둘','resolved','종결되었다.',?,'합성 근거 문장입니다.',?,'2026-01-01T00:00:00Z')",
        (thread_id, mail_id, mail_id),
    )
    conn.execute(
        "INSERT INTO thread_card_issue_history(thread_id,issue_no,seq,status,reason,mail_id,quote,at)"
        " VALUES (?,1,1,'open','처음 열렸다.',?,'합성 근거 문장입니다.','2026-01-01T00:00:00Z')",
        (thread_id, mail_id),
    )
    conn.execute(
        "INSERT INTO thread_card_issue_item(thread_id,issue_no,item_no,kind,text,mail_id,quote)"
        " VALUES (?,1,1,'decision','합성 결정을 확정했다.',?,'합성 근거 문장입니다.')",
        (thread_id, mail_id),
    )
    conn.execute(
        "INSERT INTO thread_card_issue_link(thread_id,a,b) VALUES (?,1,2)",
        (thread_id,),
    )


@pytest.fixture
def store_with_issue_card(tmp_path: Path) -> Iterator[Store]:
    store = open_store(tmp_path)
    try:
        _seed_issue_card(store)
        yield store
    finally:
        store.close()


@pytest.fixture
def env(tmp_path: Path) -> Iterator[Env]:
    value = Env(tmp_path)
    try:
        value.add(1)
        _seed_issue_card(value.store, thread_id=1, mail_id=1)
        yield value
    finally:
        value.store.close()


def test_issue_tables_cascade_on_purge(store_with_issue_card: Store) -> None:
    conn = store_with_issue_card.writer
    conn.execute(
        "INSERT INTO event(type,payload,created_at) VALUES ('mail.purged',json_object('mail_id',11),'t')"
    )
    for table in (
        "thread_card",
        "thread_card_issue",
        "thread_card_issue_history",
        "thread_card_issue_item",
        "thread_card_issue_link",
    ):
        assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0  # noqa: S608


def test_old_card_job_skips_issue_cards(env: Env) -> None:
    assert tc.pending_threads(env.c, env.state, ()) == []
    assert tc.pending_threads(env.c, env.state, (), include_details=True) == []
    value = tc.thread_input(env.c, 1, env.state, ())
    assert value is not None
    assert not tc.is_pending(env.c, value)
    assert tc.pending_detail_hash(env.c, 1) is None

    env.make()
    assert env.calls == []
    assert env.c.execute("SELECT format FROM thread_card WHERE thread_id=1").fetchone()[0] == 2
    assert env.c.execute("SELECT COUNT(*) FROM thread_card_issue WHERE thread_id=1").fetchone()[0] == 2


def test_retry_failed_and_recent_maintenance_skip_issue_cards(env: Env) -> None:
    env.c.execute("UPDATE thread_card SET failed_hash='other' WHERE thread_id=1")
    job = tc.ThreadCardsJob(env.store.data_dir / "okf", env.state, env.gateway)
    runner = JobRunner(env.store, {tc.CARDS: job})
    assert runner.run(runner.submit(tc.CARDS, {"retry_failed": True})) == JobState.DONE
    assert env.calls == []
    assert env.c.execute("SELECT format FROM thread_card WHERE thread_id=1").fetchone()[0] == 2

    # 모든 구성원이 등재에서 빠져도 옛 RecentJob 정리가 형식 판 2 카드를 지우지 않는다.
    env.states[1] = "excluded"
    recent = recent_runner(env)
    assert recent.run(recent.submit(RECENT)) == JobState.DONE
    assert env.c.execute("SELECT format FROM thread_card WHERE thread_id=1").fetchone()[0] == 2
    assert env.c.execute("SELECT COUNT(*) FROM thread_card_issue WHERE thread_id=1").fetchone()[0] == 2
