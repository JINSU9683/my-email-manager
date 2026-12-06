"""이슈 카드 저장·불러오기·부분 지문·실패 보존·고정 한 줄을 검증한다."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from mailmgr.features.interpretation import issue_store as istore
from mailmgr.features.interpretation import thread_cards as tc
from mailmgr.features.interpretation.domain.issue_card import (
    ISSUE_FORMAT,
    Evidence,
    History,
    Issue,
    IssueCard,
    IssueItem,
)
from mailmgr.features.interpretation.domain.thread_card import Line

from .test_thread_cards import Env


@pytest.fixture
def env(tmp_path: Path) -> Iterator[Env]:
    value = Env(tmp_path)
    try:
        yield value
    finally:
        value.store.close()


def _sample_card() -> IssueCard:
    ev1 = Evidence(1, "납기는 10월 15일로 확정합니다.")
    ev2 = Evidence(2, "검수 일정을 10월 20일로 변경했습니다.")
    i1 = Issue(
        no=1,
        title="납기 확정",
        status="resolved",
        judgment="납기가 확정되었다.",
        evidence=ev1,
        opened_n=1,
        history=(History("resolved", "납기가 확정되었다.", ev1, "2026-01-01T09:00:00+09:00"),),
        items=(
            IssueItem(
                no=1,
                kind="decision",
                text="납기를 10월 15일로 확정했다.",
                evidence=ev1,
                state="superseded",
            ),
        ),
    )
    i2 = Issue(
        no=2,
        title="검수 일정 변경",
        status="open",
        judgment="검수 일정을 확인 중이다.",
        evidence=ev2,
        opened_n=2,
        history=(History("open", "검수 일정을 확인 중이다.", ev2, "2026-01-02T09:00:00+09:00"),),
        items=(
            IssueItem(
                no=1,
                kind="decision",
                text="검수 일정을 10월 20일로 변경했다.",
                evidence=ev2,
                replaces=(1, 1),
            ),
            IssueItem(
                no=2,
                kind="action",
                text="박가람이 검수 일정을 회신한다.",
                evidence=ev2,
                owner="박가람",
                due="10월 18일",
                direction="waiting",
                state="done",
                state_evidence=ev2,
            ),
        ),
    )
    return IssueCard("납기와 검수 일정을 정리했다.", (i1, i2), frozenset({(1, 2)}))


def test_save_and_load_roundtrip(env: Env) -> None:
    env.add(1, body="납기는 10월 15일로 확정합니다. 상세 내용입니다.")
    env.add(2, parent=1, body="검수 일정을 10월 20일로 변경했습니다. 확인 부탁드립니다.")
    value = tc.thread_input(env.c, 1, env.state, ())
    assert value is not None
    card = _sample_card()
    lines = (Line(1, "납기 확정 안내", "decision"), Line(2, "검수 일정 변경 공유", "report"))

    istore.save_card(
        env.c,
        value,
        card,
        lines,
        upto_n=2,
        model="fake-model",
        run_id=None,
        truncated=False,
        dropped=1,
    )
    stored = istore.load_card(env.c, 1, value.members)
    assert stored is not None
    assert stored.card == card
    assert stored.format == ISSUE_FORMAT
    assert stored.method == "llm"
    assert stored.truncated is False
    assert istore.progress(env.c, 1, value) == (2, 2)
    row = env.card(1)
    assert row["state"] == "open"
    assert row["dropped"] == 1
    assert row["mail_count"] == 2


def test_partial_hash_equals_full_when_all_reflected(env: Env) -> None:
    env.add(1, body="첫 번째 메일 본문입니다.")
    env.add(2, parent=1, body="두 번째 메일 본문입니다.")
    env.add(3, parent=2, body="세 번째 메일 본문입니다.")
    value = tc.thread_input(env.c, 1, env.state, ())
    assert value is not None
    full = istore.issue_fingerprint(value.parts)
    assert istore.partial_hash(value, 3) == full
    assert istore.partial_hash(value, 2) != full
    assert istore.partial_hash(value, 1) != istore.partial_hash(value, 2)


def test_failure_keeps_card_and_sets_full_failed_hash(env: Env) -> None:
    env.add(1, body="납기는 10월 15일로 확정합니다. 상세 내용입니다.")
    env.add(2, parent=1, body="검수 일정을 10월 20일로 변경했습니다. 확인 부탁드립니다.")
    value = tc.thread_input(env.c, 1, env.state, ())
    assert value is not None
    card = _sample_card()
    lines = (Line(1, "납기 확정 안내", "decision"), Line(2, "검수 일정 변경 공유", "report"))
    istore.save_card(env.c, value, card, lines, upto_n=2, model="m", run_id=None, truncated=True, dropped=0)

    env.add(3, parent=2, body="추가 회신 메일입니다.")
    value3 = tc.thread_input(env.c, 1, env.state, ())
    assert value3 is not None
    istore.save_failure(env.c, value3, model="m", run_id=None)

    row = env.card(1)
    assert row["status"] == "done"
    assert row["failed_hash"] == value3.input_hash
    stored = istore.load_card(env.c, 1, value3.members)
    assert stored is not None
    assert stored.card == card
    assert istore.progress(env.c, 1, value3) == (2, 3)


def test_reflected_ignores_blank_failure_rows(env: Env) -> None:
    env.add(1, body="첫 메일 본문입니다.")
    value = tc.thread_input(env.c, 1, env.state, ())
    assert value is not None
    istore.save_failure(env.c, value, model="m", run_id=None)
    assert env.card(1)["status"] == "failed"
    assert env.c.execute("SELECT COUNT(*) FROM thread_card_mail WHERE thread_id=1").fetchone()[0] == 1
    assert istore.reflected(env.c, 1) == {}
    assert istore.progress(env.c, 1, value) == (0, 1)


def test_frozen_lines_kept_on_save(env: Env) -> None:
    env.add(1, body="납기는 10월 15일로 확정합니다. 상세 내용입니다.")
    env.add(2, parent=1, body="검수 일정을 10월 20일로 변경했습니다. 확인 부탁드립니다.")
    value = tc.thread_input(env.c, 1, env.state, ())
    assert value is not None
    card = _sample_card()
    istore.save_card(
        env.c,
        value,
        card,
        (Line(1, "고정된 첫 한 줄", "request"),),
        upto_n=1,
        model="m",
        run_id=None,
        truncated=True,
        dropped=0,
    )
    istore.save_card(
        env.c,
        value,
        card,
        (Line(1, "바뀌면 안 되는 한 줄", "other"), Line(2, "두 번째 한 줄", "report")),
        upto_n=2,
        model="m",
        run_id=None,
        truncated=False,
        dropped=0,
    )
    rows = {
        int(r["mail_id"]): (r["line"], r["role"])
        for r in env.c.execute("SELECT mail_id,line,role FROM thread_card_mail WHERE thread_id=1")
    }
    assert rows[1] == ("고정된 첫 한 줄", "request")
    assert rows[2] == ("두 번째 한 줄", "report")
    # truncated는 이전 값과 OR 유지
    assert env.card(1)["truncated"] == 1
