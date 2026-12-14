"""실행 사건 500개 상한: 끝난 호출의 글 조각 합치기와 구조 사건 보존, 커서(after) 재연결(2026-12-14)."""

import json
from collections import defaultdict
from typing import Any

import pytest

from mailmgr.features.qa.events import EventBuffer

STRUCTURE = {"model_start", "model_end", "tool_start", "tool_end", "draft", "verify", "end"}
DELTAS = ("thinking_delta", "assistant_delta", "draft_delta")


def long_turn(buffer: EventBuffer, calls: int = 40, *, finish: bool = True) -> dict[tuple[str, int], str]:
    """호출 40회, 호출마다 생각 6조각·본문 8조각, 서브 에이전트 글과 도구를 섞은 긴 턴."""
    texts: dict[tuple[str, int], str] = defaultdict(str)
    for call in range(1, calls + 1):
        buffer.emit(dict(type="stage", node="agent"))
        buffer.emit(dict(type="model_start", stage="qa_main", call=call))
        for n in range(6):
            text = f"생각{call}-{n} "
            texts["thinking_delta", call] += text
            buffer.emit(dict(type="thinking_delta", call=call, attempt=call, text=text))
        for n in range(8):
            text = f"본문{call}-{n} "
            texts["assistant_delta", call] += text
            buffer.emit(dict(type="assistant_delta", call=call, attempt=call, text=text))
        buffer.emit(dict(type="model_end", stage="qa_main", call=call, status="done"))
        buffer.emit(dict(type="tokens", input=call, cached_input=0, output=1))
        if call % 5 == 0:
            buffer.emit(dict(type="tool_start", id=f"t{call}", name="explore", args={}))
            buffer.emit(dict(type="subagent_text", parent_id=f"t{call}", text=f"서브{call}"))
            buffer.emit(dict(type="tool_end", id=f"t{call}", status="done", summary={}))
    if finish:
        buffer.emit(dict(type="draft", attempt=calls, text="최종 답", outcome="final"))
        buffer.emit(dict(type="verify", kept=1, removed=[]))
        buffer.end("done")
    return texts


def joined(events: list[dict[str, Any]]) -> dict[tuple[str, int], str]:
    """화면처럼 같은 종류·호출의 조각을 이어 붙인다."""
    out: dict[tuple[str, int], str] = defaultdict(str)
    for e in events:
        if e["type"] in DELTAS:
            out[e["type"], e["call"]] += e["text"]
    return out


def client_merge(left: list[dict[str, Any]], right: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """화면(ask.tsx)의 merge: 같은 seq는 새 것으로 바꾸고 seq 순으로 둔다."""
    return sorted({e["seq"]: e for e in [*left, *right]}.values(), key=lambda e: e["seq"])


def test_long_turn_merges_finished_fragments_and_keeps_every_structure_event():
    buffer = EventBuffer(clock=lambda: 1)
    texts = long_turn(buffer)
    events = buffer.snapshot()["events"]
    emitted = buffer.seq
    assert emitted > 700 and len(events) <= 500
    # 조각을 합쳐 자리가 났으므로 아무것도 버리지 않았다(서브 에이전트 글도 남는다).
    assert not buffer.snapshot()["truncated"]
    assert sum(e["type"] == "subagent_text" for e in events) == 8
    counts = defaultdict(int)
    for e in events:
        counts[e["type"]] += 1
    assert counts["model_start"] == counts["model_end"] == 40
    assert counts["tool_start"] == counts["tool_end"] == 8
    assert counts["draft"] == counts["verify"] == counts["end"] == 1
    # 글은 한 글자도 잃지 않고, 호출·종류마다 한 사건이 된다.
    assert joined(events) == texts
    # 상한에 닿을 때만 합치므로 마지막 넘침 뒤 호출의 조각은 그대로일 수 있다. 앞 호출은 한 사건이다.
    assert sum(e["type"] == "thinking_delta" and e["call"] == 1 for e in events) == 1
    # 번호는 늘 오름차순이고 기억한 위치는 밖으로 나가지 않는다.
    assert [e["seq"] for e in events] == sorted(e["seq"] for e in events)
    assert "_parts" not in json.dumps(buffer.snapshot())


def test_merged_event_takes_last_seq_and_first_time():
    clock = iter(range(1000))
    buffer = EventBuffer(clock=lambda: float(next(clock)))
    buffer.started = 0
    buffer.emit(dict(type="model_start", call=1))
    for text in ("가", "나", "다"):
        buffer.emit(dict(type="thinking_delta", call=1, attempt=1, text=text))
    buffer.emit(dict(type="model_end", call=1, status="done"))
    first, last = buffer.events[1], buffer.events[3]
    for _ in range(500):
        buffer.emit(dict(type="subagent_text", text="채움"))
    merged = next(e for e in buffer.snapshot()["events"] if e["type"] == "thinking_delta")
    assert (merged["text"], merged["seq"], merged["t"]) == ("가나다", last["seq"], first["t"])
    assert set(merged) == {"type", "call", "attempt", "text", "seq", "t"}


def test_running_call_fragments_are_not_merged():
    buffer = EventBuffer(clock=lambda: 1)
    long_turn(buffer, 30, finish=False)
    buffer.emit(dict(type="model_start", call=31))
    for n in range(5):
        buffer.emit(dict(type="draft_delta", call=31, attempt=31, text=f"흐름{n}"))
    for _ in range(200):
        buffer.emit(dict(type="stage", node="agent"))
    live = [e for e in buffer.snapshot()["events"] if e["type"] == "draft_delta"]
    assert [e["text"] for e in live] == [f"흐름{n}" for n in range(5)]


@pytest.mark.parametrize("cursor_at", ["before", "first", "middle", "last", "after"])
def test_reconnect_cursor_inside_merged_range_neither_drops_nor_duplicates(cursor_at):
    buffer = EventBuffer(clock=lambda: 1)
    buffer.emit(dict(type="model_start", call=1))
    parts = [f"조각{n} " for n in range(6)]
    seqs = []
    for text in parts:
        buffer.emit(dict(type="assistant_delta", call=1, attempt=1, text=text))
        seqs.append(buffer.seq)
    cursor = {"before": seqs[0] - 1, "first": seqs[0], "middle": seqs[2], "last": seqs[-1]}.get(cursor_at)
    buffer.emit(dict(type="model_end", call=1, status="done"))
    if cursor is None:
        cursor = buffer.seq
    # 화면이 커서까지 받아 둔 상태(합치기 전).
    seen = buffer.snapshot()["events"]
    held = [e for e in seen if e["seq"] <= cursor]
    for _ in range(500):  # 상한을 넘겨 합치게 한다
        buffer.emit(dict(type="subagent_text", text="채움"))
    assert sum(e["type"] == "assistant_delta" for e in buffer.snapshot()["events"]) == 1
    view = client_merge(held, buffer.snapshot(after=cursor)["events"])
    assert joined(view)["assistant_delta", 1] == "".join(parts)
    # SSE처럼 커서 뒤를 차례로 받아도 같다.
    streamed = [e for e in buffer.snapshot(after=cursor)["events"] if e["seq"] > cursor]
    assert joined(held + streamed)["assistant_delta", 1] == "".join(parts)


def test_reset_splits_merging_so_cleared_text_stays_cleared():
    def fold(events: list[dict[str, Any]]) -> str:
        """화면(mainTexts)처럼 같은 시도에서 reset이면 본문을 비운다."""
        body = ""
        for e in events:
            if e["type"] in {"assistant_delta", "draft_delta"}:
                body = "" if e.get("reset") else body
                if e["type"] == "assistant_delta":
                    body += e["text"]
        return body

    buffer = EventBuffer(clock=lambda: 1)
    buffer.emit(dict(type="model_start", call=1))
    for text in ("버릴", " 글"):
        buffer.emit(dict(type="assistant_delta", call=1, attempt=1, text=text))
    buffer.emit(dict(type="draft_delta", call=1, attempt=1, text="", reset=True))
    for text in ("남길", " 글"):
        buffer.emit(dict(type="assistant_delta", call=1, attempt=1, text=text))
    buffer.emit(dict(type="model_end", call=1, status="done"))
    before = fold(buffer.snapshot()["events"])
    for _ in range(500):
        buffer.emit(dict(type="subagent_text", text="채움"))
    events = buffer.snapshot()["events"]
    assert before == fold(events) == "남길 글"
    assert [e["text"] for e in events if e["type"] == "assistant_delta"] == ["버릴 글", "남길 글"]


def test_structure_events_survive_when_merging_is_not_enough():
    buffer = EventBuffer(clock=lambda: 1)
    for call in range(1, 61):
        buffer.emit(dict(type="model_start", call=call))
        buffer.emit(dict(type="model_end", call=call, status="done"))
        buffer.emit(dict(type="tool_start", id=f"t{call}", name="sh", args={}))
        buffer.emit(dict(type="tool_end", id=f"t{call}", status="done", summary={}))
        for n in range(10):
            buffer.emit(dict(type="subagent_text", text=f"서브{call}-{n}"))
            buffer.emit(dict(type="stage", node="agent"))
    buffer.emit(dict(type="draft", attempt=1, text="답", outcome="final"))
    buffer.emit(dict(type="verify", kept=1, removed=[]))
    buffer.end("done")
    snapshot = buffer.snapshot()
    kinds = defaultdict(int)
    for e in snapshot["events"]:
        kinds[e["type"]] += 1
    assert snapshot["truncated"]
    assert kinds["model_start"] == kinds["model_end"] == kinds["tool_start"] == kinds["tool_end"] == 60
    assert kinds["draft"] == kinds["verify"] == kinds["end"] == 1
    assert len(snapshot["events"]) <= 500


def test_redact_and_char_limit_still_apply_to_merged_events():
    buffer = EventBuffer(clock=lambda: 1)
    long_turn(buffer, finish=False)
    buffer.redact()
    events = buffer.snapshot(after=3)["events"]
    assert all(e["text"] == "" for e in events if e["type"] in DELTAS)


def test_live_call_fragments_merge_only_when_finished_calls_are_not_enough():
    # 한 호출이 흐르는 동안 조각만으로 상한을 넘으면(실제 턴: 한 호출 본문 194조각) 앞 사건을 버리지 않고
    # 이미 쌓인 조각을 합친다. 연결된 화면은 커서 뒤 새 조각만 받고, 다시 붙는 화면은 커서 뒤 글만 받는다.
    buffer = EventBuffer(clock=lambda: 1)
    for n in range(50):
        buffer.emit(dict(type="subagent_text", text=f"서브{n}"))
    buffer.emit(dict(type="model_start", call=1))
    sent: list[dict[str, Any]] = []
    cursor, middle = 0, 0
    parts = [f"{n}," for n in range(600)]
    for n, text in enumerate(parts):
        buffer.emit(dict(type="assistant_delta", call=1, attempt=1, text=text))
        new = buffer.snapshot(after=cursor)["events"]  # SSE처럼 커서 뒤를 받는다
        sent += new
        cursor = new[-1]["seq"] if new else cursor
        if n == 300:
            middle = cursor
    assert not buffer.snapshot()["truncated"]
    assert sum(e["type"] == "subagent_text" for e in buffer.snapshot()["events"]) == 50
    assert joined(sent)["assistant_delta", 1] == "".join(parts)
    held = [e for e in sent if e["seq"] <= middle]
    view = client_merge(held, buffer.snapshot(after=middle)["events"])
    assert joined(view)["assistant_delta", 1] == "".join(parts)


def test_merged_parts_are_bounded_and_beyond_the_bound_old_dropping_applies(monkeypatch):
    from mailmgr.features.qa import events as module

    monkeypatch.setattr(module, "MAX_MERGED_PARTS", 100)
    buffer = EventBuffer(clock=lambda: 1)
    texts = long_turn(buffer, 60, finish=False)
    kept = buffer.snapshot()["events"]
    parts = sum(len(e.get("_parts") or ()) for e in buffer.events)
    assert 0 < parts <= 100
    assert buffer.truncated and len(kept) <= 500
    # 합친 사건은 이어진 조각 그대로다(위치를 뭉개지 않는다). 흐르는 중에 합친 것은 앞부분일 수 있다.
    for e in buffer.events:
        if e.get("_parts"):
            assert e["text"] in texts[e["type"], e["call"]]


def finished_calls_scenario():
    """끝난 호출을 합치는 경우: 호출 40회, 호출마다 조각 14개."""
    for call in range(1, 41):
        yield dict(type="model_start", stage="qa_main", call=call)
        for n in range(6):
            yield dict(type="thinking_delta", call=call, attempt=call, text=f"생각{call}-{n} ")
        for n in range(8):
            yield dict(type="assistant_delta", call=call, attempt=call, text=f"본문{call}-{n} ")
        yield dict(type="model_end", stage="qa_main", call=call, status="done")
        yield dict(type="subagent_text", text=f"서브{call}")


def live_call_scenario():
    """흐르는 호출까지 합치는 경우: 서브 에이전트 글 50개 뒤 한 호출의 본문 600조각."""
    for n in range(50):
        yield dict(type="subagent_text", text=f"서브{n}")
    yield dict(type="model_start", stage="qa_main", call=1)
    for n in range(600):
        yield dict(type="assistant_delta", call=1, attempt=1, text=f"{n},")
    yield dict(type="model_end", stage="qa_main", call=1, status="done")


@pytest.mark.parametrize(
    ("scenario", "mid"),
    [(finished_calls_scenario, ("assistant_delta", 2, 3)), (live_call_scenario, ("assistant_delta", 1, 300))],
    ids=["finished", "live"],
)
def test_stream_reconnect_and_saved_poll_neither_drop_nor_duplicate(scenario, mid):
    from mailmgr.features.qa.events import cursor_events

    buffer = EventBuffer(clock=lambda: 1)
    expected: dict[tuple[str, int], str] = defaultdict(str)
    streamed: list[dict[str, Any]] = []
    cursor = 0
    held: list[dict[str, Any]] = []
    seen: dict[tuple[str, int], int] = defaultdict(int)
    for event in scenario():
        buffer.emit(event)
        if event["type"] in DELTAS:
            expected[event["type"], event["call"]] += event["text"]
            seen[event["type"], event["call"]] += 1
            if (event["type"], event["call"], seen[event["type"], event["call"]]) == mid:
                held = buffer.snapshot()["events"]  # 이 화면은 여기서 끊긴다
        new = buffer.snapshot(after=cursor)["events"]  # 연결을 유지한 화면(SSE)
        streamed += new
        cursor = new[-1]["seq"] if new else cursor
    buffer.end("done")
    streamed += buffer.snapshot(after=cursor)["events"]
    assert any(e.get("_parts") for e in buffer.events)
    gap = held[-1]["seq"]
    reconnected = client_merge(held, buffer.snapshot(after=gap)["events"])
    record = buffer.record()
    saved_poll = client_merge(held, cursor_events(record["events"], record.get("event_parts"), gap))
    for view in (streamed, reconnected, saved_poll):
        assert joined(view) == expected
        assert len({e["seq"] for e in view}) == len(view)
    assert not record["truncated"] and "_parts" not in json.dumps(record["events"])
