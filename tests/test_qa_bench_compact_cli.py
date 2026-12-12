import json
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from features.qa.fakes import setup, tool
from mailmgr.app import cli, qa, search_runtime
from mailmgr.app.assembly import open_store
from mailmgr.core.llm import LlmResult
from mailmgr.features.qa.compact import Compaction
from mailmgr.features.qa.domain.answer import Answer
from mailmgr.features.qa.domain.ledger import Ledger
from mailmgr.features.qa.graph import RunResult
from mailmgr.features.qa.ports import TokenUsage
from mailmgr.features.qa.runner import QaRunner
from mailmgr.features.qa.transcript import EvaluationHistory

FIXTURE = Path(__file__).parent / "fixtures" / "compact_scenarios.json"


@pytest.fixture(autouse=True)
def fake_model_release(monkeypatch):
    from mailmgr.app import assembly

    monkeypatch.setattr(assembly, "release_model", lambda *a, **kw: None)
    monkeypatch.setattr("mailmgr.features.interpretation.adapters.ollama.is_off", lambda url: False)


@pytest.fixture
def bench(tmp_path, monkeypatch):
    with closing(open_store(tmp_path / "data", tmp_path / "config")) as store:
        config = store.config
        with store.batch() as conn:
            conn.execute(
                "INSERT INTO mail(id,internet_message_id,created_at) VALUES(4,?,'now')",
                ("<cx-m1@example.invalid>",),
            )

    class Runtime:
        lease = None
        embedding = SimpleNamespace(query_ready=True)

        def __init__(self, settings):
            pass

        def start_warmup(self):
            pass

        def close(self):
            pass

    runner = QaRunner(tmp_path / "data", lambda _: setup(), config=config)
    monkeypatch.setattr(search_runtime, "SearchRuntime", Runtime)
    monkeypatch.setattr(qa, "build_runner", lambda *a, **kw: runner)
    monkeypatch.setattr(qa, "build_judge", lambda *a, **kw: None)

    def invoke(*args):
        cli.main(
            [
                "qa",
                "bench-compact",
                "--data-dir",
                str(tmp_path / "data"),
                "--config-dir",
                str(config.config_dir),
                *map(str, args),
            ]
        )

    yield invoke, runner
    runner.close()


def record(summary, trigger="auto", method="native", reason=None, instructions=""):
    usage = TokenUsage(8000, 6000, 300)
    return Compaction(trigger, instructions, summary, 9000, 1200, method, reason, seconds=2.5, tokens=usage)


def test_bench_compact_writes_scenario_rows_and_summary_table(bench, tmp_path, monkeypatch, capsys):
    invoke, runner = bench
    seen = []

    def run_once(question, history):
        seen.append((question, history.limits))
        dialogue = history.dialogue
        dialogue.ledger_state = {"evidence": [{"number": 1}, {"number": 2}], "images": []}
        if question == "둘째 질문":
            dialogue.compactions.append(
                record(
                    "담당자 김합성, 9월 3일 시험 [1] [7]\n"
                    "납기 9월 10일로 확정\n"
                    "보류 사유는 확인 안 됨: 협력사 사정"
                )
            )
        answer = "담당자는 김합성입니다." if question.startswith("탐침") else "중간 답"
        return RunResult(Answer(answer, (), (), "answered", 0), Ledger(), {}, 1, 1, 0)

    def compact_once(history, instructions):
        assert instructions == "A 건만 남겨"
        made = record(
            "A 건: 시험 일정 9월 3일", "manual", "text", reason="tool_call", instructions=instructions
        )
        history.dialogue.compactions.append(made)
        return made

    monkeypatch.setattr(runner, "run_once", run_once)
    monkeypatch.setattr(runner, "compact_once", compact_once)
    prompt = tmp_path / "v1.md"
    prompt.write_text("[대화 압축 요청] 합성 변형", encoding="utf-8")
    report = tmp_path / "R.jsonl"
    invoke("--scenarios", FIXTURE, "--report", report, "--prompt", prompt)

    on, off = dict(auto_compact=True, auto_compact_pct=30), dict(auto_compact=False, auto_compact_pct=100)
    assert ("첫 질문", on) in seen and ("다른 첫 질문", {"evidence_mode": "direct", **off}) in seen
    assert runner.compact_prompt == "[대화 압축 요청] 합성 변형"
    rows = {row["id"]: row for row in map(json.loads, report.read_text(encoding="utf-8").splitlines())}
    auto, manual, idle = rows["CX-1"], rows["CX-6"], rows["CX-0"]
    assert auto["prompt"] == "v1" and auto["mode"] == "compact" and auto["kind"] == 9
    assert auto["compaction_count"] == 1 and auto["methods"] == {"native": 1}
    [entry] = auto["compactions"]
    assert entry["turn"] == 2 and entry["summary"].startswith("담당자 김합성")
    assert entry["tokens"] == {"input": 8000, "cached_input": 6000, "output": 300}
    assert auto["must_keep"] == [True, False] and auto["must_keep_rate"] == 0.5
    # 확인 안 됨으로 옮긴 줄은 위반이 아니고, 사실로 옮긴 줄만 센다.
    assert auto["must_not"] == [True, False] and auto["must_not_violations"] == 1
    assert auto["unknown_refs"] == 1
    assert auto["score"]["answer_correct"] is True
    assert manual["fallback_reasons"] == ["tool_call"] and manual["instructions_followed"] is True
    assert manual["compactions"][0]["turn"] == 1 and manual["compactions"][0]["trigger"] == "manual"
    assert idle["compacted"] is False and idle["must_keep_rate"] is None

    output = capsys.readouterr().out
    assert "탐침 정답 100.0%" in output and "압축 없던 실행 1" in output and "지표에 든 실행 2" in output
    assert "must_not 위반 1" in output and "장부 밖 [n] 1" in output and "대비책(글 방식) 50.0%" in output
    assert "대비책 이유: tool_call 1" in output
    assert "CX-1 (종류 9) · 압축 1" in output


def test_bench_compact_no_compact_skips_scenarios_that_do_not_fit(bench, tmp_path, monkeypatch, capsys):
    invoke, runner = bench
    seen = []

    def run_once(question, history):
        seen.append(tuple(sorted(history.limits.items())))
        return RunResult(Answer("담당자는 김합성입니다.", (), (), "answered", 0), Ledger(), {}, 1, 1, 0)

    monkeypatch.setattr(runner, "run_once", run_once)
    monkeypatch.setattr(runner, "compact_once", lambda *a: pytest.fail("압축 없이 돌린다"))
    report = tmp_path / "base.jsonl"
    invoke("--scenarios", FIXTURE, "--report", report, "--no-compact")
    rows = [json.loads(line) for line in report.read_text(encoding="utf-8").splitlines()]
    assert {row["id"] for row in rows} == {"CX-1", "CX-0"}
    assert set(seen) == {(("auto_compact", False), ("auto_compact_pct", 100))}
    assert all(row["mode"] == "no_compact" and row["compaction_count"] == 0 for row in rows)
    output = capsys.readouterr().out
    assert "창에 들지 않는 시나리오는 압축 없이 돌리지 않습니다: CX-6" in output


def test_compact_once_summarizes_evaluation_dialogue_with_main_model(tmp_path):
    with closing(open_store(tmp_path / "data", tmp_path / "config")) as store:
        config = store.config
    # 근거 없이 낸 빈 답은 근거 찾기를 한 번 거쳐 메인에 다시 묻는다.
    empty = tool("submit_answer", answer="", not_found=[])
    deps = setup(
        empty,
        LlmResult("형식 아님", 1, "fake", "fake"),
        empty,
        LlmResult("A 건 요약", 1, "fake", "fake"),
        per_call=TokenUsage(10, 4, 2),
    )
    runner = QaRunner(tmp_path / "data", lambda _: deps, config=config)
    try:
        history = EvaluationHistory()
        runner.run_once("합성 질문", history)
        made = runner.compact_once(history, "A 건만 남겨")
    finally:
        runner.close()
    assert (made.trigger, made.method, made.reason) == ("manual", "native", None)
    assert made.instructions == "A 건만 남겨" and made.tokens == TokenUsage(10, 4, 2)
    assert history.dialogue.compactions == [made]
    assert "A 건 요약" in history.dialogue.messages[0].value.text
    stage, messages, *_ = deps.llm.calls[-1]
    assert stage == "qa_main" and messages[-1].text.endswith("사용자 요청: A 건만 남겨")


def test_repeat_summary_prints_kind_that_failed_in_every_repeat(capsys):
    from mailmgr.features.qa import compact_bench

    group = dict(scored=0, probe_correct_rate=None, must_keep_rate=None, fallback_reasons={})
    combined = compact_bench.aggregate(
        [dict(by_kind={3: group}, probe_correct_rate=0.5), dict(by_kind={3: group}, probe_correct_rate=1.0)]
    )

    assert combined["by_kind"][3]["probe_correct_rate"] is None
    assert combined["probe_correct_rate"] == dict(mean=0.75, min=0.5, max=1.0)
    assert cli._format_bench_metric(combined["by_kind"][3]["probe_correct_rate"], ".1%") == "해당 없음"
