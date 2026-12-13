import json
import os
from datetime import UTC, datetime, timedelta

import pytest

from mailmgr.features.qa import trace


def _recorder(tmp_path, turn_id=1, mode="on", **kwargs):
    return trace.Recorder(trace.turn_path(tmp_path, turn_id), mode, **kwargs)


def _records(tmp_path, turn_id):
    return [json.loads(line) for line in trace.read(tmp_path, turn_id)]


def test_mode_follows_setting_and_env_overrides(monkeypatch, tmp_path):
    monkeypatch.delenv("MAILMGR_QA_TRACE", raising=False)
    assert trace.mode(True) == "on" and trace.mode(False) == "off"
    status = trace.status(tmp_path, True)
    assert status["enabled"] and status["source"] == "setting"
    assert status["retention_days"] == 7 and status["max_total_mb"] == 500
    monkeypatch.setenv("MAILMGR_QA_TRACE", "0")
    assert trace.mode(True) == "off" and trace.status(tmp_path, True)["source"] == "env"
    monkeypatch.setenv("MAILMGR_QA_TRACE", "1")
    assert trace.mode(False) == "on"
    monkeypatch.setenv("MAILMGR_QA_TRACE", "failed")
    assert trace.mode(False) == "failed"


def test_off_writes_nothing_but_still_tracks_failure(tmp_path):
    recorder = _recorder(tmp_path, mode="off")
    recorder.record(dict(kind="model", phase="start", span="m1", parent="turn", stage="qa_main"))
    error = RuntimeError("x")
    recorder.record(
        dict(
            kind="model",
            phase="end",
            span="m1",
            parent="turn",
            stage="qa_main",
            status="failed",
            _exception=error,
        )
    )
    assert recorder.context() == ("qa_main", "m1", error)
    assert recorder.finish({"status": "failed"}, failed=True) is None
    assert not trace.directory(tmp_path).exists()


def test_records_have_common_fields_and_start_end_lines(tmp_path):
    recorder = _recorder(tmp_path, 7)
    recorder.record(dict(kind="turn_start", span="turn", parent=None, question="질문"))
    recorder.record(dict(kind="tool", phase="start", span="t:c1", parent="m1", name="explore"))
    assert recorder.context() == (None, "t:c1", None)
    recorder.record(dict(kind="tool", phase="end", span="t:c1", parent="m1", name="explore", status="done"))
    path = recorder.finish({"status": "done"}, failed=False)
    assert path is not None and path.name == "turn-7.jsonl"
    records = _records(tmp_path, 7)
    assert [r["seq"] for r in records] == [1, 2, 3, 4]
    assert all(r["v"] == 2 and "at" in r and "t" in r for r in records)
    assert [(r["kind"], r.get("phase")) for r in records] == [
        ("turn_start", None),
        ("tool", "start"),
        ("tool", "end"),
        ("end", None),
    ]
    assert recorder.last_ok_span == "t:c1"


def test_failed_mode_keeps_only_failed_turns(tmp_path):
    ok = _recorder(tmp_path, 1, mode="failed")
    ok.record(dict(kind="turn_start", span="turn", parent=None))
    assert ok.finish({"status": "done"}, failed=False) is None
    assert not trace.read(tmp_path, 1)
    bad = trace.Recorder(trace.eval_path(tmp_path, "Q-01/t1"), "failed")
    bad.record(dict(kind="turn_start", span="turn", parent=None))
    path = bad.finish({"status": "failed", "failure": {"code": "model.http_5xx"}}, failed=True)
    assert path is not None and path.exists() and path.parent.parent.name == "eval"
    assert path.name.startswith("Q-01_t1-")


def test_secrets_are_masked(tmp_path):
    recorder = _recorder(tmp_path, 2, secrets=("fake-secret-value-123",))
    recorder.record(
        dict(
            kind="model",
            phase="end",
            span="m1",
            parent="turn",
            stage="qa_main",
            status="done",
            input={"messages": [{"content": "키는 fake-secret-value-123 이고 Bearer abcdefghijkl"}]},
            raw={"headers": {"Authorization": "Bearer zzz"}, "api_key": "sk-abcdefghijklmnop"},
        )
    )
    text = "\n".join(trace.read(tmp_path, 2))
    assert "fake-secret-value-123" not in text and "abcdefghijkl" not in text
    assert "sk-abcdefghijklmnop" not in text and "zzz" not in text


def test_long_fields_are_shortened_and_large_files_drop_big_fields(tmp_path):
    recorder = _recorder(tmp_path, 3, max_file_bytes=1000)
    long = "가" * (trace.MAX_FIELD_CHARS + 10)
    recorder.record(dict(kind="tool", phase="end", span="t:a", parent="turn", status="done", result=long))
    recorder.record(dict(kind="tool", phase="end", span="t:b", parent="turn", status="done", result="뒤"))
    recorder.finish({"status": "done"}, failed=False)
    first, second, end = _records(tmp_path, 3)
    assert first["truncated"] == {"result": trace.MAX_FIELD_CHARS + 10}
    assert len(first["result"]) < trace.MAX_FIELD_CHARS + 100
    assert second["result"] == {"omitted": 1}
    assert end["kind"] == "end"


def test_main_messages_are_deduplicated_and_restored_by_span(tmp_path):
    recorder = _recorder(tmp_path, 4)
    first = [{"type": "system", "content": "s"}, {"type": "human", "content": "질문"}]
    second = [*first, {"type": "ai", "content": "호출"}, {"type": "tool", "content": "결과"}]
    for span, messages in (("m1", first), ("m2", second)):
        recorder.record(
            dict(
                kind="model",
                phase="end",
                span=span,
                parent="turn",
                stage="qa_main",
                status="done",
                input={"messages": messages},
            )
        )
    raw = _records(tmp_path, 4)
    assert raw[1]["input"]["messages"][0] == {"same_as": "m1", "count": 2}
    assert len(raw[1]["input"]["messages"]) == 3
    restored = trace.read_span(tmp_path, 4, "m2")
    assert restored is not None and restored["records"][0]["input"]["messages"] == second


def test_index_summarizes_big_fields_and_reads_v1(tmp_path):
    recorder = _recorder(tmp_path, 5)
    recorder.record(
        dict(kind="tool", phase="end", span="t:a", parent="turn", status="done", result="결과 글")
    )
    recorder.finish({"status": "failed", "failure": {"code": "model.connection"}}, failed=True)
    index = trace.read_index(tmp_path, 5)
    assert index is not None and index["version"] == 2 and index["status"] == "failed"
    assert index["failure"] == {"code": "model.connection"}
    assert index["records"][0]["result"] == {"chars": 4}
    old = trace.directory(tmp_path) / datetime.now(UTC).date().isoformat() / "turn-6.jsonl"
    old.write_text(
        json.dumps({"kind": "model", "response": "답"}, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    legacy = trace.read_index(tmp_path, 6)
    assert legacy is not None and legacy["version"] == 1 and len(legacy["lines"]) == 1
    assert trace.read_index(tmp_path, 99) is None


def test_deleted_file_is_not_recreated_by_late_records(tmp_path):
    recorder = _recorder(tmp_path, 8)
    recorder.record(dict(kind="turn_start", span="turn", parent=None))
    trace.remove(tmp_path, [8])
    recorder.record(dict(kind="tool", phase="end", span="t:a", parent="turn", status="done"))
    recorder.finish({"status": "stopped"}, failed=False)
    assert not trace.read(tmp_path, 8)


def test_close_interrupted_appends_end_with_last_ok_span(tmp_path):
    recorder = _recorder(tmp_path, 9)
    recorder.record(dict(kind="model", phase="end", span="m1", parent="turn", stage="qa_main", status="done"))
    recorder.record(dict(kind="tool", phase="start", span="t:x", parent="m1", name="explore"))
    assert trace.close_interrupted(tmp_path, 9) == "m1"
    end = _records(tmp_path, 9)[-1]
    assert end["kind"] == "end" and end["failure"]["code"] == "turn.interrupted"
    assert end["failure"]["last_ok_span"] == "m1"
    assert trace.close_interrupted(tmp_path, 9) is None  # 이미 끝 줄이 있으면 덧붙이지 않는다


def test_prune_removes_old_deleted_and_over_cap(tmp_path):
    for tid in (1, 2, 3):
        recorder = _recorder(tmp_path, tid)
        recorder.record(dict(kind="turn_start", span="turn", parent=None, question="가" * 100))
    old = trace.directory(tmp_path) / (datetime.now(UTC) - timedelta(days=8)).date().isoformat()
    old.mkdir()
    (old / "turn-1.jsonl").write_text("{}", encoding="utf-8")
    trace.prune(tmp_path, {1, 3})
    assert trace.read(tmp_path, 1) and not trace.read(tmp_path, 2) and trace.read(tmp_path, 3)
    assert not (old / "turn-1.jsonl").exists()
    # 상한을 넘으면 오래된 파일부터 지운다.
    newer = trace.turn_path(tmp_path, 3)
    os.utime(trace.turn_path(tmp_path, 1), (1, 1))
    trace.prune(tmp_path, {1, 3}, max_total=newer.stat().st_size)
    assert not trace.read(tmp_path, 1) and trace.read(tmp_path, 3)


def test_invalid_turn_id_is_rejected(tmp_path):
    with pytest.raises(ValueError):
        trace.read(tmp_path, 0)
