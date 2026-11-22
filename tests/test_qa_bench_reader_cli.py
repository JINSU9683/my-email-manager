import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from features.qa.fakes import setup
from mailmgr.app import cli, qa, search_runtime
from mailmgr.app.assembly import open_store
from mailmgr.core.llm import DataClass, LlmResult
from mailmgr.core.llm.config import Endpoint, EndpointKind, load_stage, save_endpoint, save_stage
from mailmgr.core.llm.defaults import package_prompt
from mailmgr.features.qa import reader
from mailmgr.features.qa.ports import EvidenceResult
from mailmgr.features.qa.runner import QaRunner


def test_bench_reader_runs_all_repeats_before_judging_and_does_not_save_eval(tmp_path, monkeypatch, capsys):
    data, config = tmp_path / "data", tmp_path / "config"
    store = open_store(data, config)
    runner = QaRunner(data, lambda _: setup(), config=store.config)
    for name in ("first", "second"):
        save_endpoint(
            store.config, Endpoint(name, EndpointKind.OPENAI, f"http://{name}.invalid", frozenset(DataClass))
        )
    save_stage(store.config, replace(load_stage(store.config, "qa_reader"), endpoint="first"))
    save_stage(store.config, replace(load_stage(store.config, "qa_eval_judge"), endpoint="second"))
    store.close()
    events = []
    monkeypatch.setattr(qa, "build_runner", lambda *a, **kw: runner)
    monkeypatch.setattr(qa, "release_qa_models", lambda _: events.append("release"))
    monkeypatch.setattr(
        search_runtime, "SearchRuntime", lambda _: SimpleNamespace(close=lambda: events.append("close"))
    )

    def explore(task, *, ledger, **kwargs):
        assert load_stage(runner.config, "qa_reader").endpoint == "second"
        events.append("read")
        number = ledger.add_chunk(4, "합성 근거", header={})
        return EvidenceResult((number,), note="화면에 나오지 않는 합성 메모")

    class Gateway:
        def __init__(self, *args, **kwargs):
            pass

        def prepare(self, stage, messages, *args, **kwargs):
            assert "합성 근거" in messages[0].content
            assert load_stage(runner.config, "qa_reader").endpoint == "first"
            configured = load_stage(runner.config, stage)

            def run_detached():
                events.append("judge")
                result = LlmResult('{"verdict":"clean","reason":"합성 이유"}', 1, "fake", configured.endpoint)
                return SimpleNamespace(rows=[], result=result, error=None)

            return SimpleNamespace(st=configured, run_detached=run_detached)

    monkeypatch.setattr(reader, "explore", explore)
    monkeypatch.setattr(qa, "LlmGateway", Gateway)
    monkeypatch.setenv("MAILMGR_CONFIG_DIR", str(config))
    questions = tmp_path / "qa.json"
    questions.write_text('[{"id":"a","type":"unresolved","question":"합성 질문"}]', encoding="utf-8")
    report = tmp_path / "R.jsonl"
    cli.main(
        [
            "qa",
            "bench-reader",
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
    store = open_store(data, config)
    try:
        with store.reader() as conn:
            assert conn.execute("SELECT COUNT(*) FROM qa_eval_run").fetchone()[0] == 0
    finally:
        store.close()


@pytest.mark.parametrize(
    ("mode", "stages"),
    [("local", ["qa_eval_judge"]), ("external", ["qa_eval_judge_external", "qa_eval_judge_backup"])],
)
def test_reader_judge_uses_configured_stages_with_packaged_prompt(tmp_path, monkeypatch, mode, stages):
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
    judges = qa.build_reader_judge(data, config, mode=mode)
    assert judges.primary("합성 채점 입력", False).verdict == "clean"
    if mode == "external":
        assert judges.backup("합성 채점 입력", False).verdict == "clean"
    else:
        assert judges.backup is None
    assert seen == stages
