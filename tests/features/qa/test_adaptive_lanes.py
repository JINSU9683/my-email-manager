"""평가 칸 수 자동 조정: 하나씩 줄이고 하나씩 늘린다. 가짜 시계·가짜 호출 결과만 쓴다."""

from __future__ import annotations

import threading
import time
from datetime import datetime

import pytest

from mailmgr.core.llm import gateway as gw
from mailmgr.core.llm.gateway import CallSignal
from mailmgr.features.qa import adaptive_lanes as al
from mailmgr.features.qa.adaptive_lanes import AdaptiveLanes, parse_auto


class Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def make(low=1, high=8, start=4):
    clock, lines = Clock(), []
    lanes = AdaptiveLanes(
        "nvidia",
        low,
        high,
        start=start,
        clock=clock,
        wall=lambda: datetime(2026, 12, 13, 20, 0),
        log=lines.append,
    )
    return lanes, clock, lines


def signal(clock, outcome="ok", *, started=None, seconds=6.4, tokens=100, endpoint="nvidia"):
    return CallSignal(endpoint, outcome, clock.now if started is None else started, seconds, tokens)


def oks(lanes, clock, n=al.INCREASE_AFTER, seconds=6.4):
    for _ in range(n):
        clock.now += 1
        lanes.observe(signal(clock, seconds=seconds))


@pytest.mark.parametrize(
    ("text", "bounds"),
    [("auto", (1, 16)), ("auto(2-8)", (2, 8)), (" auto(3-3) ", (3, 3)), ("9", None), ("", None)],
)
def test_parse_auto(text, bounds):
    assert parse_auto(text) == bounds


@pytest.mark.parametrize("text", ["auto(0-4)", "auto(5-2)", "auto(1-17)"])
def test_parse_auto_rejects_bad_range(text):
    with pytest.raises(ValueError, match="1~16"):
        parse_auto(text)


@pytest.mark.parametrize("outcome", ["rate_limited", "timeout", "server_error"])
def test_failure_from_new_call_drops_one_lane(outcome):
    lanes, clock, lines = make()
    clock.now += 1
    lanes.observe(signal(clock, outcome))
    assert lanes.limit == 3
    assert lines == ["2026-12-13T20:00:00 nvidia 4→3 " + outcome]


def test_failures_of_calls_sent_before_the_drop_do_not_drop_again():
    """줄인 뒤에는 그 뒤에 보낸 호출의 실패만 다음 줄임 근거다(연달아 깎이지 않게)."""
    lanes, clock, _ = make()
    clock.now += 1
    before = clock.now - 0.5
    lanes.observe(signal(clock, "rate_limited"))
    for _ in range(5):  # 줄이기 전에 보냈던 호출들이 늦게 실패해 들어온다
        lanes.observe(signal(clock, "rate_limited", started=before))
    assert lanes.limit == 3
    clock.now += 1
    lanes.observe(signal(clock, "timeout"))  # 줄인 뒤 보낸 호출의 실패
    assert lanes.limit == 2
    clock.now += 1
    lanes.observe(signal(clock, "server_error"))
    assert lanes.limit == 1


def test_never_below_minimum():
    lanes, clock, lines = make(low=2, start=2)
    for _ in range(3):
        clock.now += 1
        lanes.observe(signal(clock, "rate_limited"))
    assert lanes.limit == 2 and lines == []


def test_steady_successes_add_one_lane_up_to_maximum():
    lanes, clock, lines = make(high=5)
    oks(lanes, clock)
    assert lanes.limit == 5 and lines[-1].startswith("2026-12-13T20:00:00 nvidia 4→5 성공 60회")
    oks(lanes, clock)
    assert lanes.limit == 5


def test_no_increase_within_hold_after_a_drop_then_increase_after_it():
    lanes, clock, _ = make()
    clock.now += 1
    lanes.observe(signal(clock, "rate_limited"))
    oks(lanes, clock)
    assert lanes.limit == 3
    clock.now += al.HOLD_AFTER_DECREASE
    oks(lanes, clock)
    assert lanes.limit == 4


def test_slow_successes_do_not_add_lanes():
    lanes, clock, _ = make()
    lanes._state.limit = lanes.high  # 최대에서 기준 지연(가장 좋은 묶음)만 잡는다
    oks(lanes, clock, seconds=6.4)
    lanes._state.limit = 4
    oks(lanes, clock, seconds=6.4 * (al.SLOW_RATIO + 0.5))
    assert lanes.limit == 4
    oks(lanes, clock, seconds=6.4)
    assert lanes.limit == 5


def test_other_endpoint_and_other_outcomes_are_ignored():
    lanes, clock, _ = make()
    clock.now += 1
    lanes.observe(signal(clock, "rate_limited", endpoint="judge"))
    lanes.observe(signal(clock, "other"))
    assert lanes.limit == 4


def test_latency_uses_output_token_floor():
    assert al.latency(CallSignal("n", "ok", 0, 6.4, 10)) == pytest.approx(6.4 / al.LATENCY_FLOOR_TOKENS)
    assert al.latency(CallSignal("n", "ok", 0, 6.4, None)) == pytest.approx(6.4 / al.LATENCY_FLOOR_TOKENS)
    assert al.latency(CallSignal("n", "ok", 0, 6.4, 640)) == pytest.approx(0.01)


def test_summary_lists_lane_segments_with_question_counts():
    lanes, clock, _ = make()
    lanes.started()
    clock.now += 1
    lanes.observe(signal(clock, "timeout"))
    lanes.started()
    lanes.started()
    lanes.close()
    assert (
        lanes.summary()
        == "칸 구간(nvidia, 자동 1~8): 4칸 20:00:00~20:00:00 문항 1 · 3칸 20:00:00~20:00:00 문항 2"
    )


def test_queue_keeps_running_questions_and_takes_fewer_after_a_drop():
    """줄이면 돌던 문항은 끝까지 하고, 새 문항은 동시에 줄인 칸 수까지만 돈다."""
    from mailmgr.features.qa import evaluation

    lanes = AdaptiveLanes("nvidia", 1, 4, start=4)
    questions = [
        evaluation.Question(f"q{i}", "fact", (evaluation.QuestionTurn(f"{i}", (), ("x",)),))
        for i in range(12)
    ]
    guard = threading.Lock()
    running = 0
    peak_after_drop = 0
    peak_late = 0
    dropped = threading.Event()
    first_wave = threading.Barrier(4, timeout=5)

    def answer(q, _stopped):
        nonlocal running, peak_after_drop, peak_late
        index = int(q.id[1:])
        with guard:
            running += 1
            if dropped.is_set():
                peak_after_drop = max(peak_after_drop, running)
            if index >= 4:
                peak_late = max(peak_late, running)
        if index < 4:
            first_wave.wait()  # 처음 네 문항이 함께 돈다
            if index == 0:
                gw._notify_call(CallSignal("nvidia", "rate_limited", time.monotonic(), 1.0, 10))
                time.sleep(0.05)
                gw._notify_call(CallSignal("nvidia", "rate_limited", time.monotonic(), 1.0, 10))
                dropped.set()
            time.sleep(0.1)
        else:
            time.sleep(0.02)
        with guard:
            running -= 1
        return {"id": q.id, "type": q.type, "turns": [], "score": {}}

    batch = evaluation.collect_answers(
        questions,
        answer,
        lambda _q, _row: False,
        settings={},
        report=None,
        resume=False,
        lanes=evaluation.AnswerLanes(("nvidia",) * 4, "nvidia", frozenset({"qa_main"}), lanes),
        cancel_running=lambda: None,
    )
    assert len(batch.rows) == 12
    assert lanes.limit == 2
    assert peak_after_drop <= 4  # 이미 돌던 첫 네 문항은 끊지 않는다
    assert peak_late <= 2  # 줄인 뒤 시작한 문항은 줄인 칸 수까지만 함께 돈다
    assert [s.lanes for s in lanes.segments] == [4, 3, 2]
    assert sum(s.questions for s in lanes.segments) == 12
    assert sum(s.questions for s in lanes.segments[2:]) >= 1


def test_one_retried_429_does_not_drop_a_lane():
    lanes, clock, lines = make()
    clock.now += 1
    lanes.observe(signal(clock, "retried_429"))
    oks(lanes, clock, 3)
    assert lanes.limit == 4 and lines == []


def test_fifteen_retried_429_in_recent_sixty_drop_one_lane():
    lanes, clock, lines = make()
    for n in range(al.RETRIED_WINDOW):
        clock.now += 1
        lanes.observe(signal(clock, "retried_429" if n % 4 == 0 else "ok"))
    assert lanes.limit == 3
    assert lines == ["2026-12-13T20:00:00 nvidia 4→3 재시도 429 15/57"]


def test_retried_429_spread_wider_than_window_does_not_drop():
    lanes, clock, _ = make(high=4)
    for n in range(100):
        clock.now += 1
        lanes.observe(signal(clock, "retried_429" if n % 5 == 0 else "ok"))
    assert lanes.limit == 4


def test_retried_429_is_not_counted_as_success_for_increase():
    lanes, clock, _ = make()
    for _ in range(al.INCREASE_AFTER - 1):
        clock.now += 1
        lanes.observe(signal(clock))
    clock.now += 1
    lanes.observe(signal(clock, "retried_429"))
    assert lanes.limit == 4
    clock.now += 1
    lanes.observe(signal(clock))
    assert lanes.limit == 5
