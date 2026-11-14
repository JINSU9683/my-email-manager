import json
from datetime import UTC, datetime, timedelta

from mailmgr.features.qa import trace


def test_trace_off_writes_nothing(tmp_path, monkeypatch):
    monkeypatch.delenv("MAILMGR_QA_TRACE", raising=False)
    trace.Writer(tmp_path, 1).write({"kind": "model", "response": "답변"})
    assert not trace.directory(tmp_path).exists()


def test_trace_on_writes_jsonl_per_turn(tmp_path, monkeypatch):
    monkeypatch.setenv("MAILMGR_QA_TRACE", "1")
    writer = trace.Writer(tmp_path, 7)
    writer.write({"kind": "tool", "name": "explore", "args": {"task": "찾기"}})
    writer.write({"kind": "model", "response": "답변"})
    assert len(list(trace.directory(tmp_path).glob("*/turn-7.jsonl"))) == 1
    lines = trace.read(tmp_path, 7)
    assert len(lines) == 2 and json.loads(lines[0])["args"]["task"] == "찾기"
    monkeypatch.delenv("MAILMGR_QA_TRACE")
    assert trace.read(tmp_path, 7) == lines
    trace.remove(tmp_path, [7])
    assert trace.read(tmp_path, 7) == []


def test_trace_prunes_files_older_than_seven_days_and_deleted_turns(tmp_path, monkeypatch):
    monkeypatch.setenv("MAILMGR_QA_TRACE", "1")
    trace.Writer(tmp_path, 1).write({"response": "있음"})
    trace.Writer(tmp_path, 2).write({"response": "삭제됨"})
    old = trace.directory(tmp_path) / (datetime.now(UTC) - timedelta(days=8)).date().isoformat()
    old.mkdir()
    (old / "turn-1.jsonl").write_text("{}", encoding="utf-8")
    trace.prune(tmp_path, {1})
    assert len(trace.read(tmp_path, 1)) == 1
    assert not trace.read(tmp_path, 2)
    assert not (old / "turn-1.jsonl").exists()
