import json
from types import SimpleNamespace

import pytest

from features.qa.fakes import BODY, setup
from mailmgr.app import cli, qa, search_runtime
from mailmgr.app.assembly import open_eval_store, open_store
from mailmgr.features.qa import explore_bench
from mailmgr.features.qa.runner import QaRunner


@pytest.mark.parametrize("use_old_conditions", (False, True))
def test_bench_semantic_search_repeats_and_rejudges_without_exposing_report_text(
    tmp_path, monkeypatch, capsys, use_old_conditions
):
    data, config = tmp_path / "data", tmp_path / "config"
    monkeypatch.setenv("MAILMGR_CONFIG_DIR", str(config))
    store = open_store(data, config)
    events = []
    grade = dict(quotes=[dict(source=1, quote=BODY)])

    def deps_factory(_):
        events.append("find")
        return setup(grade)

    runner = QaRunner(data, deps_factory, config=store.config)
    store.close()
    monkeypatch.setattr(qa, "build_runner", lambda *args, **kwargs: runner)
    monkeypatch.setattr(qa, "release_qa_models", lambda _: events.append("release"))
    monkeypatch.setattr(
        search_runtime,
        "SearchRuntime",
        lambda _: SimpleNamespace(close=lambda: events.append("close")),
    )
    monkeypatch.setattr(cli, "_warmup_qa_search", lambda _: events.append("warmup"))

    def judge(payload, known):
        assert BODY in payload and not known
        events.append("judge")
        return explore_bench.BenchJudgement("misleading", "합성 판정")

    monkeypatch.setattr(qa, "build_bench_judge", lambda *a, **k: explore_bench.BenchJudges(judge))
    questions = tmp_path / "qa.json"
    questions.write_text('[{"id":"a","type":"unresolved","question":"합성 질문"}]', encoding="utf-8")
    report = tmp_path / "R.jsonl"
    args = ["qa", "bench-semantic-search", "--data-dir", str(data)]
    conditions = []
    source = tmp_path / "before.jsonl"
    if use_old_conditions:
        step = dict(
            tool="semantic_search", conditions=dict(query="합성 질문", variants=["변형"], people=["김"])
        )
        row = dict(id="a", turns=[dict(process=dict(steps=[step]))])
        source.write_text(json.dumps(row) + "\n", encoding="utf-8")
        conditions = ["--conditions-from", str(source)]
    cli.main([*args, "--qa-file", str(questions), "--report", str(report), "--repeat", "2", *conditions])
    assert events == ["warmup", "find", "find", "close", "release", "judge", "judge"]
    assert not report.exists()
    first, second = (report.with_suffix(f".r{index}.jsonl") for index in (1, 2))
    row = json.loads(first.read_text(encoding="utf-8"))
    assert row["repeat"] == 1 and row["verdict"] == "misleading"
    assert row["conditions_source"] == (str(source) if use_old_conditions else "default")
    assert row["history"][2]["register"]["quote"] == BODY
    cli.main([*args, "--rejudge", str(first), "--rejudge", str(second)])
    assert events[-2:] == ["judge", "judge"] and events.count("find") == 2
    assert first.with_suffix(".rejudged-local.repeat.json").exists()
    total = json.loads(report.with_suffix(".repeat.json").read_text(encoding="utf-8"))
    assert total["runs"] == 2 and total["clean_rate"]["mean"] == 0
    output = capsys.readouterr().out
    if use_old_conditions:
        assert output.splitlines().count("옛 조건 variants 1건·people 1건은 버렸습니다") == 1
    assert all(marker not in output for marker in (BODY, "합성 질문", "합성 판정"))
    store = open_eval_store(data, config)
    try:
        with store.writer as conn:
            assert conn.execute("SELECT COUNT(*) FROM qa_eval_run").fetchone()[0] == 0
    finally:
        store.close()


@pytest.mark.parametrize("option", [["--conditions-from", "prior.jsonl"], ["--with-explore"]])
def test_bench_semantic_search_rejudge_rejects_search_options(option, capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["qa", "bench-semantic-search", "--rejudge", "report.jsonl", *option])
    assert exc.value.code == 1
    assert option[0] in capsys.readouterr().err
