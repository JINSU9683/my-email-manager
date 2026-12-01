import json
from dataclasses import replace
from threading import Barrier
from types import SimpleNamespace

import pytest

from features.qa.fakes import setup
from mailmgr.app import cli, qa, search_runtime
from mailmgr.app.assembly import open_eval_store, open_store
from mailmgr.core.llm import DataClass, LlmResult
from mailmgr.core.llm.config import Endpoint, EndpointKind, load_stage, save_endpoint, save_stage
from mailmgr.core.llm.defaults import package_prompt
from mailmgr.features.qa import evaluation
from mailmgr.features.qa import explore as explore_agent
from mailmgr.features.qa.ports import EvidenceResult
from mailmgr.features.qa.runner import QaRunner


def test_bench_explore_runs_all_repeats_before_judging_and_does_not_save_eval(tmp_path, monkeypatch, capsys):
    data, config = tmp_path / "data", tmp_path / "config"
    store = open_store(data, config)
    runner = QaRunner(data, lambda _: setup(), config=store.config)
    for name in ("first", "second"):
        save_endpoint(
            store.config, Endpoint(name, EndpointKind.OPENAI, f"http://{name}.invalid", frozenset(DataClass))
        )
    save_stage(store.config, replace(load_stage(store.config, "qa_explore"), endpoint="first"))
    save_stage(store.config, replace(load_stage(store.config, "qa_eval_judge"), endpoint="second"))
    store.close()
    events = []
    monkeypatch.setattr(qa, "build_runner", lambda *a, **kw: runner)
    monkeypatch.setattr(qa, "release_qa_models", lambda _: events.append("release"))
    monkeypatch.setattr(
        search_runtime, "SearchRuntime", lambda _: SimpleNamespace(close=lambda: events.append("close"))
    )

    def explore(task, *, ledger, **kwargs):
        assert load_stage(runner.config, "qa_explore").endpoint == "second"
        events.append("read")
        number = ledger.add_chunk(4, "합성 근거", header={})
        return EvidenceResult((number,), note="화면에 나오지 않는 합성 메모")

    class Gateway:
        def __init__(self, *args, **kwargs):
            pass

        def prepare(self, stage, messages, *args, **kwargs):
            assert "합성 근거" in messages[0].content
            assert load_stage(runner.config, "qa_explore").endpoint == "first"
            configured = load_stage(runner.config, stage)

            def run_detached():
                events.append("judge")
                result = LlmResult('{"verdict":"clean","reason":"합성 이유"}', 1, "fake", configured.endpoint)
                return SimpleNamespace(rows=[], result=result, error=None)

            return SimpleNamespace(st=configured, run_detached=run_detached)

    monkeypatch.setattr(explore_agent, "explore", explore)
    monkeypatch.setattr(qa, "LlmGateway", Gateway)
    monkeypatch.setenv("MAILMGR_CONFIG_DIR", str(config))
    questions = tmp_path / "qa.json"
    questions.write_text('[{"id":"a","type":"unresolved","question":"합성 질문"}]', encoding="utf-8")
    report = tmp_path / "R.jsonl"
    cli.main(
        [
            "qa",
            "bench-explore",
            "--data-dir",
            str(data),
            "--qa-file",
            str(questions),
            "--mode",
            "bare",
            "--repeat",
            "2",
            "--report",
            str(report),
            "--endpoints",
            "sec?nd:2",
        ]
    )
    assert events == ["read", "read", "close", "release", "judge", "judge"]
    assert not report.exists()
    for index in (1, 2):
        row = json.loads(report.with_suffix(f".r{index}.jsonl").read_text(encoding="utf-8"))
        assert row["repeat"] == index and row["verdict"] == "clean"
        assert row["endpoint"] == "second"
        assert (row["judge_by"], row["judge_endpoint"]) == ("local", "second")
    total = json.loads(report.with_suffix(".repeat.json").read_text(encoding="utf-8"))
    assert total["runs"] == 2 and total["clean_rate"]["mean"] == 1
    output = capsys.readouterr().out
    assert all(text not in output for text in ("합성 메모", "합성 질문", "합성 근거", "합성 이유"))
    store = open_eval_store(data, config)
    try:
        with store.writer as conn:
            assert conn.execute("SELECT COUNT(*) FROM qa_eval_run").fetchone()[0] == 0
    finally:
        store.close()


@pytest.mark.parametrize(
    ("mode", "stages"),
    [("local", ["qa_eval_judge"]), ("external", ["qa_eval_judge_external", "qa_eval_judge_backup"])],
)
def test_explore_judge_uses_configured_stages_with_packaged_prompt(tmp_path, monkeypatch, mode, stages):
    data = tmp_path / "data"
    store = open_store(data, tmp_path / "config")
    config = store.config
    store.close()
    seen = []

    class Gateway:
        def __init__(self, *args, **kwargs):
            pass

        def prepare(self, stage, messages, classification, *, validate, fit, server_wait):
            prepared = SimpleNamespace(st=load_stage(config, stage))

            def run_detached():
                assert prepared.st.system_prompt == package_prompt("qa_eval_reader_judge")
                assert fit(1000) == messages and classification is DataClass.COMPANY_MAIL and server_wait
                seen.append(stage)
                result = LlmResult('{"verdict":"clean","reason":"합성 이유"}', 1, "fake", "fake")
                validate(result.text)
                return SimpleNamespace(rows=[], result=result, error=None)

            prepared.run_detached = run_detached
            return prepared

    monkeypatch.setattr(qa, "LlmGateway", Gateway)
    judges = qa.build_bench_judge(data, config, mode=mode)
    assert judges.primary("합성 채점 입력", False).verdict == "clean"
    if mode == "external":
        assert judges.backup("합성 채점 입력", False).verdict == "clean"
    else:
        assert judges.backup is None
    assert seen == stages


def _report_row(qid, verdict, *, has_input=False, known=True):
    row = dict(
        id=qid,
        type="body" if known else "unresolved",
        mode="hint",
        repeat=1,
        answer_mail_ids=[4] if known else [],
        verdict=verdict,
        reason="이전 합성 판정",
        judge_by="external" if verdict == "partial" else None,
        trace={},
        note="합성 메모",
        llm_calls=1,
        tokens={"input": 42},
        seconds=0.5,
        failed=verdict == "failed",
        overlap=known and has_input,
    )
    if has_input:
        row["judge_input"] = json.dumps(
            dict(
                question=qid,
                answer="합성 정답",
                must_contain=[],
                has_answer_evidence=known,
                evidence="합성 근거",
            ),
            ensure_ascii=False,
        )
        if verdict == "partial":
            row["judge_endpoint"] = "old"
    return row


@pytest.mark.parametrize(
    ("mode", "stage"), [("local", "qa_eval_judge"), ("external", "qa_eval_judge_external")]
)
def test_bench_explore_rejudge_keeps_originals_and_distributes_judge_calls(
    tmp_path, monkeypatch, capsys, mode, stage
):
    data, config = tmp_path / "data", tmp_path / "config"
    store = open_store(data, config)
    for name in ("lane-a", "lane-b"):
        save_endpoint(
            store.config, Endpoint(name, EndpointKind.OPENAI, f"http://{name}.invalid", frozenset(DataClass))
        )
    save_stage(store.config, replace(load_stage(store.config, stage), endpoint="lane-a"))
    store.close()
    monkeypatch.setenv("MAILMGR_CONFIG_DIR", str(config))
    monkeypatch.setattr(qa, "build_runner", lambda *a, **kw: pytest.fail("탐색 실행기를 만들었습니다"))
    monkeypatch.setattr(
        search_runtime, "SearchRuntime", lambda *a, **kw: pytest.fail("검색 실행기를 만들었습니다")
    )
    monkeypatch.setattr(evaluation, "JUDGE_RETRY_DELAYS", (0, 0))
    barrier = Barrier(2, timeout=5)
    calls = []

    class Gateway:
        def __init__(self, *args, **kwargs):
            pass

        def prepare(self, actual_stage, messages, *args, **kwargs):
            assert actual_stage == stage
            payload = json.loads(messages[0].content)
            configured = load_stage(store.config, stage)

            def run_detached():
                calls.append((payload["question"], configured.endpoint))
                barrier.wait()
                verdict = "sufficient" if payload["has_answer_evidence"] else "misleading"
                result = LlmResult(
                    json.dumps(dict(verdict=verdict, reason="새 합성 판정")), 1, "fake", configured.endpoint
                )
                return SimpleNamespace(rows=[], result=result, error=None)

            return SimpleNamespace(st=configured, run_detached=run_detached)

    monkeypatch.setattr(qa, "LlmGateway", Gateway)
    first = [
        _report_row("합성 질문 A", "partial", has_input=True),
        _report_row("합성 질문 B", "judge_failed", has_input=True, known=False),
        _report_row("합성 질문 C", "clean", known=False),
    ]
    second = [
        _report_row("합성 질문 A", "partial"),
        _report_row("합성 질문 D", "failed"),
        _report_row("합성 질문 E", "none"),
    ]
    reports = [tmp_path / f"bench-t3c-hint.r{i}.jsonl" for i in (1, 2)]
    for path, rows in zip(reports, (first, second), strict=True):
        lines = [json.dumps(row, ensure_ascii=False) for row in rows]
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    originals = [path.read_bytes() for path in reports]
    cli.main(
        [
            "qa",
            "bench-explore",
            "--data-dir",
            str(data),
            "--rejudge",
            str(reports[0]),
            "--rejudge",
            str(reports[1]),
            "--judge",
            mode,
            "--endpoints",
            "lane-*",
        ]
    )
    assert [path.read_bytes() for path in reports] == originals
    destinations = [tmp_path / f"bench-t3c-hint.r{i}.rejudged-{mode}.jsonl" for i in (1, 2)]
    scored, copied = [
        [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] for path in destinations
    ]
    assert sorted(question for question, _ in calls) == ["합성 질문 A", "합성 질문 B"]
    assert sorted(endpoint for _, endpoint in calls) == ["lane-a", "lane-b"]
    assert [row["verdict"] for row in scored] == ["sufficient", "misleading", "clean"]
    for row, original in zip(scored[:2], first[:2], strict=True):
        assert row["judge_input"] == original["judge_input"]
        assert row["judge_by"] == mode and row["judge_endpoint"] == dict(calls)[row["id"]]
    assert scored[2] == first[2] and copied == second
    summary = json.loads(destinations[0].with_suffix(".repeat.json").read_text(encoding="utf-8"))
    assert summary["runs"] == 2
    assert summary["sufficient_rate"] == {"mean": 0.5, "min": 0.0, "max": 1.0}
    output = capsys.readouterr().out
    assert all(path.name in output for path in destinations)
    assert "2회 평균" in output and "근거 충분 50.0% (최소 0.0%, 최대 100.0%)" in output
    assert all(text not in output for text in ("합성 질문", "합성 근거", "합성 판정", "합성 메모"))


@pytest.mark.parametrize(
    "option",
    [
        ["--qa-file", "questions.json"],
        ["--select", "select.txt"],
        ["--mode", "bare"],
        ["--repeat", "1"],
        ["--resume"],
        ["--report", "destination.jsonl"],
        ["--reader-steps", "10"],
    ],
)
def test_bench_explore_rejudge_rejects_reader_options(option, capsys):
    with pytest.raises(SystemExit) as error:
        cli.main(["qa", "bench-explore", "--rejudge", "report.jsonl", *option])
    assert error.value.code == 1
    message = capsys.readouterr().err.splitlines()
    assert len(message) == 1 and "--rejudge" in message[0] and option[0] in message[0]


def test_bench_explore_rejudge_rejects_an_output_that_is_also_an_input(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("MAILMGR_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setattr(qa, "build_bench_judge", lambda *a, **kw: pytest.fail("채점기를 만들었습니다"))
    originals = [tmp_path / name for name in ("base.jsonl", "base.rejudged-local.jsonl")]
    for path in originals:
        path.write_text("\n", encoding="utf-8")
    with pytest.raises(SystemExit) as error:
        cli.main(
            [
                "qa",
                "bench-explore",
                "--data-dir",
                str(tmp_path / "data"),
                "--rejudge",
                str(originals[0]),
                "--rejudge",
                str(originals[1]),
            ]
        )
    assert error.value.code == 1
    assert "원본 보고서와 결과 파일의 경로가 겹칩니다" in capsys.readouterr().err
    assert [path.read_text(encoding="utf-8") for path in originals] == ["\n", "\n"]


@pytest.mark.parametrize(
    ("old", "new"),
    [("bench-reader", "bench-explore"), ("bench-evidence", "bench-semantic-search")],
)
def test_legacy_bench_alias_dispatches_and_stays_hidden(monkeypatch, capsys, old, new):
    commands = []
    monkeypatch.setattr(cli, "_qa_bench", lambda args: commands.append(vars(args)) or 0)
    cli.main(["qa", new, "--rejudge", "report.jsonl"])
    assert capsys.readouterr().err == ""
    cli.main(["qa", old, "--rejudge", "report.jsonl"])
    assert commands[0] == commands[1]
    warning = capsys.readouterr().err.splitlines()
    assert len(warning) == 1 and f"mailmgr qa {new}" in warning[0]
    with pytest.raises(SystemExit, match="0"):
        cli.main(["qa", "--help"])
    help_text = capsys.readouterr().out
    assert new in help_text and old not in help_text
