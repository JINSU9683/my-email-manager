import json
import threading
import time
from contextlib import closing
from dataclasses import replace
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from features.qa.fakes import BODY, setup, tool
from mailmgr.app import cli
from mailmgr.app.assembly import open_chat_store, open_eval_store, open_store
from mailmgr.app.qa_eval_api import make_router
from mailmgr.features.qa import store as persistence
from mailmgr.features.qa.ports import TokenUsage
from mailmgr.features.qa.runner import Busy, QaRunner


@pytest.fixture(autouse=True)
def fake_model_release(monkeypatch):
    from mailmgr.app import assembly

    monkeypatch.setattr(assembly, "release_model", lambda *a, **kw: None)
    monkeypatch.setattr("mailmgr.features.interpretation.adapters.ollama.is_off", lambda url: False)


def test_repeat_answers_all_runs_before_any_judging(repeat_cli, eval_endpoints, tmp_path, monkeypatch):
    from mailmgr.app import qa
    from mailmgr.features.qa import evaluation
    from mailmgr.features.qa.domain.answer import Answer
    from mailmgr.features.qa.domain.ledger import Ledger
    from mailmgr.features.qa.graph import RunResult

    invoke, _, runner = repeat_cli
    events = []

    def answer(*args):
        events.append("answer")
        return RunResult(Answer("다른 표기", (), (), "answered", 0), Ledger(), {}, 1, 1, 0)

    def judge(*args):
        events.append("judge")
        return evaluation.LaneJudgement(True, "second")

    monkeypatch.setattr(runner, "run_once", answer)

    def build_judge(*args, **kwargs):
        assert kwargs["endpoints"] == ("first", "second", "second")
        return judge

    monkeypatch.setattr(qa, "build_judge", build_judge)
    monkeypatch.setattr(qa, "release_qa_models", lambda *a: events.append("release"), raising=False)
    path = tmp_path / "questions.json"
    path.write_text(
        json.dumps([dict(id="a", type="unresolved", question="합성 질문", must_contain=["정답"])]),
        encoding="utf-8",
    )
    report = tmp_path / "eval.jsonl"
    invoke("--repeat", 3, "--qa-file", path, "--endpoints", "first,second:2", "--report", report)
    assert events == ["answer", "answer", "answer", "release", "judge", "judge", "judge"]
    for index in range(1, 4):
        row = json.loads(report.with_suffix(f".r{index}.jsonl").read_text(encoding="utf-8"))
        assert (row["score"]["judge_by"], row["score"]["judge_endpoint"]) == ("local", "second")


def test_cli_before_judge_closes_runtime_and_unloads_qa_models(repeat_cli, monkeypatch):
    from mailmgr.app import assembly, search_runtime
    from mailmgr.core.llm.config import list_stages

    invoke, _, runner = repeat_cli
    events = []
    original = runner.run_once
    monkeypatch.setattr(runner, "run_once", lambda *a: (events.append("answer"), original(*a))[1])
    monkeypatch.setattr(search_runtime.SearchRuntime, "close", lambda self: events.append("close"))
    monkeypatch.setattr(assembly, "release_model", lambda conn, stage, config: events.append(stage))
    invoke()
    stages = {
        s.stage
        for s in list_stages(runner.config)
        if s.stage.startswith("qa_")
        and s.stage not in {"qa_eval_judge", "qa_eval_judge_external", "qa_eval_judge_backup"}
    }
    assert events[0:2] == ["answer", "close"]
    assert set(events[2:]) == stages
    assert events.count("close") == 1


@pytest.fixture
def eval_endpoints(repeat_cli):
    from mailmgr.core.llm.config import (
        Endpoint,
        EndpointKind,
        load_stage,
        save_endpoint,
        save_stage,
    )

    _, _, runner = repeat_cli
    for name, url in (
        ("first", "http://first.invalid"),
        ("second", "http://second.invalid"),
        ("loopback", "http://[::1]:11434"),
        ("nvidia", "http://127.0.0.1:8767/v1"),
    ):
        save_endpoint(runner.config, Endpoint(name, EndpointKind.OPENAI, url))
    save_stage(runner.config, replace(load_stage(runner.config, "qa_main"), endpoint="first"))


@pytest.mark.parametrize("selection", ["sec?nd", "second,sec?nd,second"])
def test_single_expanded_endpoint_runs_on_caller_and_swaps_only_answer_stages(
    repeat_cli, eval_endpoints, tmp_path, monkeypatch, selection
):
    from mailmgr.core.llm.config import load_stage, save_stage

    invoke, _, runner = repeat_cli
    caller = threading.current_thread()
    original = runner.run_once
    for stage in ("qa_compact", "query_rewrite", "qa_eval_judge"):
        save_stage(runner.config, replace(load_stage(runner.config, stage), endpoint="first"))
    seen = []

    def run_once(question, history):
        stages = ("qa_main", "qa_compact", "query_rewrite", "qa_eval_judge", "qa_image")
        seen.append((threading.current_thread(), [load_stage(runner.config, s).endpoint for s in stages]))
        return original(question, history)

    monkeypatch.setattr(runner, "run_once", run_once)
    report = tmp_path / "R.jsonl"
    invoke("--endpoints", selection, "--report", report)
    assert seen == [(caller, ["second", "second", "first", "first", "ollama"])]
    assert json.loads(report.read_text(encoding="utf-8"))["endpoint"] == "second"
    assert load_stage(runner.config, "qa_main").endpoint == "first"


def test_endpoint_patterns_expand_in_name_order_and_keep_first_lane_count():
    assert cli._expand_qa_endpoints(
        " outside , nvidia*:2, nvidia2:4, outside", ("nvidia3", "nvidia2", "outside", "nvidia")
    ) == ("outside", "nvidia", "nvidia", "nvidia2", "nvidia2", "nvidia3", "nvidia3")


@pytest.mark.parametrize("count", [9, 16])
def test_endpoint_can_expand_to_multiple_lanes_with_the_same_name(count):
    assert cli._expand_qa_endpoints(f"nvidia:{count}", ("nvidia",)) == ("nvidia",) * count


def test_endpoints_share_queue_and_keep_followups_on_one_endpoint(
    repeat_cli, eval_endpoints, tmp_path, monkeypatch
):
    from mailmgr.app import qa
    from mailmgr.core.llm.config import load_stage
    from mailmgr.features.qa import evaluation
    from mailmgr.features.qa.domain.answer import Answer
    from mailmgr.features.qa.domain.ledger import Ledger
    from mailmgr.features.qa.graph import RunResult

    invoke, _, runner = repeat_cli
    slow_started, fast_finished = threading.Event(), threading.Event()
    seen = []
    judged = []
    summaries = []
    questions = [
        evaluation.Question(
            f"q{i}",
            "followup",
            (evaluation.QuestionTurn(f"{i}-a", ()), evaluation.QuestionTurn(f"{i}-b", (), ("정답",))),
        )
        for i in range(4)
    ]
    monkeypatch.setattr(evaluation, "load_questions", lambda *a, **kw: questions)

    def run_once(question, history):
        endpoint = load_stage(runner.config, "qa_main").endpoint
        seen.append((endpoint, question, tuple(t["question"] for t in history)))
        if question == "0-a":
            slow_started.set()
            assert fast_finished.wait(5)
        elif question == "1-a":
            assert slow_started.wait(5)
        elif question == "3-a":
            fast_finished.set()
        return RunResult(Answer("다른 표기", (), (), "answered", 0), Ledger(), {}, 1, 1, 0)

    def judge(question, *_):
        assert len(seen) == 8
        judged.append(question)
        return True

    monkeypatch.setattr(qa, "build_judge", lambda *a, **kw: judge)
    monkeypatch.setattr(cli, "_print_summary", summaries.append)
    monkeypatch.setattr(runner, "run_once", run_once)
    report = tmp_path / "R.jsonl"
    invoke("--endpoints", "first,second", "--report", report)
    slow = next(endpoint for endpoint, question, _ in seen if question == "0-a")
    fast = "second" if slow == "first" else "first"
    assert sorted(seen) == sorted(
        [
            (slow if i == 0 else fast, f"{i}-{turn}", (f"{i}-a",) if turn == "b" else ())
            for i in range(4)
            for turn in ("a", "b")
        ]
    )
    rows = [json.loads(line) for line in report.read_text(encoding="utf-8").splitlines()]
    assert [row["id"] for row in rows[:2]] == ["q1", "q2"]
    assert {row["id"]: row["endpoint"] for row in rows} == {
        "q0": slow,
        **dict.fromkeys(("q1", "q2", "q3"), fast),
    }
    assert judged == ["0-b", "1-b", "2-b", "3-b"]
    assert list(summaries[0]["outcomes"]) == ["q0", "q1", "q2", "q3"]
    assert load_stage(runner.config, "qa_main").endpoint == "first"

    report.write_text(json.dumps(rows[0], ensure_ascii=False) + "\n", encoding="utf-8")
    seen.clear()
    resumed_runner = QaRunner(runner.data_dir, runner.deps_factory, config=runner.config)
    monkeypatch.setattr(qa, "build_runner", lambda *a, **kw: resumed_runner)
    monkeypatch.setattr(resumed_runner, "run_once", run_once)
    monkeypatch.setattr(qa, "build_judge", lambda *a, **kw: lambda *_: True)
    invoke("--endpoints", "first,second", "--report", report, "--resume")
    assert sorted(question for _, question, _ in seen) == ["0-a", "0-b", "2-a", "2-b", "3-a", "3-b"]
    assert list(summaries[1]["outcomes"]) == ["q0", "q1", "q2", "q3"]


@pytest.mark.parametrize(
    ("selection", "expected_tokens"),
    [
        ("second,first", [("first", 20), ("second", 40)]),
        ("second:2", [("second", 40), ("second", 40)]),
        ("nvidia:9", [("nvidia", 40)] * 9),
    ],
)
def test_endpoints_repeat_runs_each_question_once_with_real_runner(
    mail_db, repeat_cli, eval_endpoints, tmp_path, eval_store, monkeypatch, selection, expected_tokens
):
    from mailmgr.core.llm.config import load_stage
    from mailmgr.features.qa import evaluation

    invoke, calls, runner = repeat_cli
    question_ids = tuple(str(index) for index in range(len(expected_tokens)))
    together = threading.Barrier(len(question_ids), timeout=5)
    monkeypatch.setattr(
        evaluation,
        "load_questions",
        lambda *a, **kw: [
            evaluation.Question(name, "unresolved", (evaluation.QuestionTurn(name, ()),))
            for name in question_ids
        ],
    )

    def deps(store):
        endpoint = load_stage(store.config, "qa_main").endpoint
        assert endpoint in {"first", "second", "nvidia"}

        def after_call():
            assert load_stage(store.config, "qa_main").endpoint == endpoint
            together.wait()
            with store.batch() as conn:
                conn.execute("INSERT INTO eval_test_write(endpoint) VALUES (?)", (endpoint,))

        return setup(
            tool("submit_answer", answer="", not_found=[]),
            per_call=TokenUsage(10 if endpoint == "first" else 20, 0, 2),
            after_call=after_call,
        )

    monkeypatch.setattr(runner, "deps_factory", deps)
    with mail_db.batch() as conn:
        conn.execute("CREATE TABLE eval_test_write(endpoint TEXT NOT NULL)")
    invoke("--endpoints", selection, "--repeat", 2, "--report", tmp_path / "R.jsonl")
    assert sorted(calls) == sorted(question_ids * 2)
    for index in (1, 2):
        rows = [
            json.loads(line)
            for line in (tmp_path / f"R.r{index}.jsonl").read_text(encoding="utf-8").splitlines()
        ]
        assert {row["id"] for row in rows} == set(question_ids)
        assert (
            sorted((row["endpoint"], row["turns"][0]["tokens"]["input"]) for row in rows) == expected_tokens
        )
    assert mail_db.writer.execute("SELECT count(*) FROM eval_test_write").fetchone()[0] == 4 * len(
        question_ids
    )
    with closing(open_chat_store(eval_store.data_dir, eval_store.config.config_dir)) as chat:
        assert chat.writer.execute("SELECT count(*) FROM qa_turn").fetchone()[0] == 0


@pytest.mark.parametrize("selection", ["first,second", "first:2"])
def test_endpoints_interrupt_cancels_running_turns_without_starting_more(
    repeat_cli, eval_endpoints, tmp_path, monkeypatch, selection
):
    from concurrent.futures import wait

    from mailmgr.features.qa import evaluation
    from mailmgr.features.qa.runner import question_cancelled

    invoke, calls, runner = repeat_cli
    started = threading.Barrier(3, timeout=5)
    cancelled = []
    monkeypatch.setattr(
        evaluation,
        "load_questions",
        lambda *a, **kw: [
            evaluation.Question(name, "unresolved", (evaluation.QuestionTurn(name, ()),)) for name in "abcd"
        ],
    )

    def after_call():
        stopped = question_cancelled.get()
        assert stopped is not None
        started.wait()
        deadline = time.monotonic() + 5
        while not stopped() and time.monotonic() < deadline:
            time.sleep(0.01)
        cancelled.append(stopped())

    def interrupt(*args, **kwargs):
        started.wait()
        monkeypatch.setattr(evaluation, "wait", wait)
        raise KeyboardInterrupt

    monkeypatch.setattr(
        runner,
        "deps_factory",
        lambda _: setup(tool("submit_answer", answer="", not_found=[]), after_call=after_call),
    )
    monkeypatch.setattr(evaluation, "wait", interrupt)
    report = tmp_path / "R.jsonl"
    with pytest.raises(SystemExit) as error:
        invoke("--endpoints", selection, "--repeat", 2, "--report", report)
    assert error.value.code == 130
    assert sorted(calls) == ["a", "b"]
    assert cancelled == [True, True]
    assert (tmp_path / "R.r1.jsonl").read_text(encoding="utf-8") == ""
    assert not (tmp_path / "R.r2.jsonl").exists()


@pytest.mark.parametrize(
    "value, message",
    [
        ("", "연결을 하나 이상"),
        (" , ", "연결을 하나 이상"),
        ("first,missing", "등록되지 않은 연결"),
        ("first,missing*", "등록되지 않은 연결"),
        ("first:0", "1~16"),
        ("nvidia:17", "1~16"),
        ("first:-1", "1~16"),
        ("first:", "1~16"),
        ("first:2.0", "1~16"),
        ("first:*", "1~16"),
        ("first,ollama", "로컬 연결"),
        ("loop*:2", "로컬 연결"),
    ],
)
def test_endpoints_rejects_invalid_connections(repeat_cli, eval_endpoints, capsys, value, message):
    invoke, calls, _ = repeat_cli
    with pytest.raises(SystemExit) as error:
        invoke("--endpoints", value)
    assert error.value.code == 1
    assert message in capsys.readouterr().err
    assert not calls


def test_endpoints_rejects_multiple_remote_answer_stage_connections(repeat_cli, eval_endpoints, capsys):
    from mailmgr.core.llm.config import load_stage, save_stage

    invoke, calls, runner = repeat_cli
    save_stage(runner.config, replace(load_stage(runner.config, "qa_image"), endpoint="second"))
    with pytest.raises(SystemExit) as error:
        invoke("--endpoints", "first,second")
    assert error.value.code == 1
    assert "질문 단계" in capsys.readouterr().err
    assert not calls


def test_endpoints_rejects_when_answer_stages_have_no_remote_connection(repeat_cli, eval_endpoints, capsys):
    from mailmgr.core.llm.config import load_stage, save_stage

    invoke, calls, runner = repeat_cli
    save_stage(runner.config, replace(load_stage(runner.config, "qa_main"), endpoint="ollama"))
    with pytest.raises(SystemExit) as error:
        invoke("--endpoints", "second")
    assert error.value.code == 1
    assert capsys.readouterr().err.strip() == (
        "질문 단계가 원격 연결을 쓰지 않습니다. 동시 실행은 질문 단계(qa_*)를 원격 연결로 설정한 뒤 쓰세요."
    )
    assert not calls


@pytest.fixture
def repeat_cli(eval_store, monkeypatch):
    from mailmgr.app import qa, search_runtime

    class Runtime:
        lease = None
        embedding = SimpleNamespace(query_ready=True)

        def __init__(self, settings):
            pass

        def start_warmup(self):
            pass

        def close(self):
            pass

    runner = QaRunner(
        eval_store.data_dir,
        lambda _: setup(tool("submit_answer", answer="", not_found=[]), per_call=TokenUsage(10, 0, 2)),
        config=eval_store.config,
    )
    calls = []
    original = runner.run_once

    def run_once(question, history):
        calls.append(question)
        return original(question, history)

    monkeypatch.setattr(runner, "run_once", run_once)
    monkeypatch.setattr(search_runtime, "SearchRuntime", Runtime)
    monkeypatch.setattr(qa, "build_runner", lambda *a, **kw: runner)
    monkeypatch.setattr(qa, "build_judge", lambda *a, **kw: None)

    def invoke(*args):
        cli.main(
            [
                "qa",
                "eval",
                "--data-dir",
                str(eval_store.data_dir),
                "--config-dir",
                str(eval_store.config.config_dir),
                *map(str, args),
            ]
        )

    yield invoke, calls, runner
    runner.close()


def test_repeat_writes_one_report_per_run_and_aggregate_file(repeat_cli, tmp_path, capsys):
    invoke, calls, _ = repeat_cli
    invoke("--repeat", 3, "--report", tmp_path / "R.jsonl")
    assert len(calls) == 3
    assert not (tmp_path / "R.jsonl").exists()
    for i in range(1, 4):
        assert json.loads((tmp_path / f"R.r{i}.jsonl").read_text(encoding="utf-8"))["id"] == "q"
    aggregate = json.loads((tmp_path / "R.repeat.json").read_text(encoding="utf-8"))
    assert aggregate["runs"] == 3 and aggregate["unknown"]["mean"] == 1
    assert aggregate["input_tokens_per_question"] == 20
    assert aggregate["per_question"]["q"]["judged"] == 0
    assert "독립 합성 질문" not in json.dumps(aggregate, ensure_ascii=False)
    output = capsys.readouterr().out
    assert output.count("평가 1문항") == 3
    assert "3회 평균" in output and "최소" in output and "최대" in output
    assert "unresolved" in output


def test_repeat_reports_judged_and_unknown_denominators_by_type(repeat_cli, tmp_path, monkeypatch, capsys):
    from features.qa.test_evaluation import question, result
    from mailmgr.features.qa import evaluation

    invoke, _, runner = repeat_cli
    questions = [
        question("fact", "unresolved", must=("합성 정답",)),
        question("unscored", "unresolved"),
        question("unknown", "unresolved", ids=()),
        question("unknown_miss", "unresolved", ids=()),
        question("body", "body", must=("합성 정답",)),
    ]
    monkeypatch.setattr(evaluation, "load_questions", lambda *a, **kw: questions)
    replies = iter(
        [result("합성 정답"), result(), result("", (), "unknown"), result(), result("합성 정답")] * 2
    )
    monkeypatch.setattr(runner, "run_once", lambda *a: next(replies))
    invoke("--repeat", 2, "--report", tmp_path / "R.jsonl")

    output = capsys.readouterr().out
    assert output.count("유형 unresolved · 판정 정확 1/1문항 · 모름 정확 1/2문항") == 2
    assert (
        "유형 unresolved · 판정 정확 평균 1.00/1문항 (최소 1, 최대 1) · 모름 정확 평균 1.00/2문항" in output
    )
    assert all("모름 정확" not in line for line in output.splitlines() if line.startswith("유형 body"))
    aggregate = json.loads((tmp_path / "R.repeat.json").read_text(encoding="utf-8"))
    assert aggregate["by_type"]["unresolved"] == {
        "count": 4,
        "judged_questions": 1,
        "judged_correct": {"mean": 1.0, "min": 1, "max": 1},
        "unknown_questions": 2,
        "unknown_correct": {"mean": 1.0, "min": 1, "max": 1},
        "unknown_correct_v2": {"mean": 1.0, "min": 1, "max": 1},
    }


def test_rejudge_prints_same_type_metrics_for_old_reports(repeat_cli, tmp_path, capsys):
    from features.qa.test_evaluation import question, result
    from mailmgr.features.qa import evaluation

    invoke, calls, _ = repeat_cli
    questions = [
        question("fact", "unresolved", must=("합성 정답",)),
        question("unknown", "unresolved", ids=()),
    ]
    reports = [tmp_path / f"old-{i}.jsonl" for i in range(2)]
    for report in reports:
        replies = iter([result("합성 정답"), result("", (), "unknown")])
        evaluation.evaluate(questions, lambda *a, replies=replies: next(replies), report=report)
        rows = [json.loads(line) for line in report.read_text(encoding="utf-8").splitlines()]
        for row in rows:
            row.pop("must_contain", None)
            row["score"].pop("judged_correct")
        report.write_text("\n".join(map(json.dumps, rows)) + "\n", encoding="utf-8")

    invoke("--rejudge", reports[0], "--rejudge", reports[1])

    assert not calls
    output = capsys.readouterr().out
    assert output.count("유형 unresolved · 판정 정확 1/1문항 · 모름 정확 1/1문항") == 2
    assert "판정 정확 평균 1.00/1문항 (최소 1, 최대 1) · 모름 정확 평균 1.00/1문항" in output


def test_repeat_resume_skips_finished_runs_and_continues_partial_run(
    mail_db, repeat_cli, eval_store, tmp_path
):
    from mailmgr.features.qa import evaluation

    invoke, calls, runner = repeat_cli
    eval_store.writer.execute(
        "INSERT INTO search_eval_question(id,question,answer_mail_ids,type,source)"
        " VALUES ('q2','둘째 합성 질문','[]','unresolved','user')"
    )
    questions = evaluation.load_questions(mail_db.writer, eval_conn=eval_store.writer)
    evaluation.evaluate(questions, runner.run_once, report=tmp_path / "R.r1.jsonl")
    evaluation.evaluate(questions[:1], runner.run_once, report=tmp_path / "R.r2.jsonl")
    calls.clear()
    invoke("--repeat", 2, "--report", tmp_path / "R.jsonl", "--resume")
    assert calls == ["둘째 합성 질문"]
    assert len((tmp_path / "R.r1.jsonl").read_text(encoding="utf-8").splitlines()) == 2
    assert len((tmp_path / "R.r2.jsonl").read_text(encoding="utf-8").splitlines()) == 2
    assert json.loads((tmp_path / "R.repeat.json").read_text(encoding="utf-8"))["questions"] == 2


def test_repeat_saves_one_eval_row_per_run_with_repeat_index(repeat_cli, eval_store):
    invoke, _, _ = repeat_cli
    invoke("--repeat", 3)
    rows = eval_store.writer.execute("SELECT settings FROM qa_eval_run ORDER BY id").fetchall()
    assert [json.loads(row[0])["repeat"] for row in rows] == [
        {"index": 1, "of": 3},
        {"index": 2, "of": 3},
        {"index": 3, "of": 3},
    ]


def test_cli_merges_multiple_qa_files(repeat_cli, tmp_path):
    invoke, calls, _ = repeat_cli
    files = [tmp_path / name for name in ("one.json", "two.json")]
    for i, path in enumerate(files):
        path.write_text(
            json.dumps([dict(id=f"Q{i}", type="unresolved", question=f"새 합성 질문 {i}")]), encoding="utf-8"
        )
    invoke("--qa-file", files[0], "--qa-file", files[1], "--repeat", 2)
    assert calls == ["새 합성 질문 0", "새 합성 질문 1"] * 2


def test_summary_prints_unscored_questions(capsys):
    from mailmgr.features.qa import evaluation

    cli._print_summary({**evaluation.summarize([]), "unscored": 2, "by_type": {}})
    assert "채점 안 함 2문항" in capsys.readouterr().out


def test_cli_names_question_and_missing_evidence_mail(repeat_cli, tmp_path, capsys):
    invoke, calls, _ = repeat_cli
    path = tmp_path / "qa.json"
    path.write_text(
        json.dumps(
            [dict(id="Q-MISSING", type="body", question="합성 질문", evidence=[{"message_id": "M-404"}])]
        ),
        encoding="utf-8",
    )
    with pytest.raises(SystemExit) as error:
        invoke("--qa-file", path)
    err = capsys.readouterr().err
    assert error.value.code != 0 and calls == []
    assert "Q-MISSING" in err and "M-404" in err


def test_repeat_uses_same_sample_for_every_run(repeat_cli, eval_store, tmp_path, monkeypatch):
    from mailmgr.features.qa import evaluation

    invoke, calls, _ = repeat_cli
    for i in range(6):
        eval_store.writer.execute(
            "INSERT INTO search_eval_question(id,question,answer_mail_ids,type,source) VALUES (?,?,?,?,?)",
            (f"q{i}", f"합성 질문 {i}", "[]", "unresolved", "user"),
        )
    original = evaluation.sample_questions
    samples = []

    def sample(questions, count, seed):
        if count is not None:
            samples.append(count)
        return original(questions, count, seed)

    monkeypatch.setattr(evaluation, "sample_questions", sample)
    invoke("--repeat", 3, "--sample", 3, "--report", tmp_path / "R.jsonl")
    assert samples == [3]
    assert len(calls) == 9 and calls[:3] == calls[3:6] == calls[6:]


def test_stop_during_repeat_keeps_finished_run_reports(repeat_cli, eval_store, tmp_path, monkeypatch):
    invoke, _, runner = repeat_cli
    original = runner.run_once
    count = 0

    def interrupted(question, history):
        nonlocal count
        count += 1
        if count == 2:
            raise KeyboardInterrupt
        return original(question, history)

    monkeypatch.setattr(runner, "run_once", interrupted)
    with pytest.raises(SystemExit) as error:
        invoke("--repeat", 3, "--report", tmp_path / "R.jsonl")
    assert error.value.code == 130
    assert json.loads((tmp_path / "R.r1.jsonl").read_text(encoding="utf-8"))["id"] == "q"
    assert not (tmp_path / "R.r3.jsonl").exists()
    assert eval_store.writer.execute("SELECT count(*) FROM qa_eval_run").fetchone()[0] == 1


@pytest.mark.parametrize("explicit", [False, True])
def test_repeat_one_behaves_as_before(repeat_cli, eval_store, tmp_path, explicit):
    invoke, calls, _ = repeat_cli
    invoke("--report", tmp_path / "R.jsonl", *(["--repeat", "1"] if explicit else []))
    assert len(calls) == 1 and (tmp_path / "R.jsonl").exists()
    assert not (tmp_path / "R.repeat.json").exists()
    assert eval_store.writer.execute("SELECT count(*) FROM qa_eval_run").fetchone()[0] == 1


@pytest.mark.parametrize("args, mode", [((), "local"), (("--judge", "external"), "external")])
def test_cli_judge_mode_is_chosen_and_saved(repeat_cli, eval_store, monkeypatch, capsys, args, mode):
    from mailmgr.app import qa

    invoke, _, _ = repeat_cli
    seen = []
    monkeypatch.setattr(qa, "build_judge", lambda *a, **kw: seen.append(kw.get("mode")))
    invoke(*args)
    assert seen == [mode]
    conn = eval_store.reader()
    try:
        assert persistence.get_eval(conn)["settings"]["judge"] == mode
    finally:
        conn.close()
    assert f"채점 {mode}" in capsys.readouterr().out


@pytest.mark.parametrize("repeat", [0, -1])
def test_repeat_rejects_non_positive_count(eval_store, repeat):
    with pytest.raises(SystemExit) as error:
        cli.main(["qa", "eval", "--data-dir", str(eval_store.data_dir), "--repeat", str(repeat)])
    assert error.value.code != 0


@pytest.fixture
def mail_db(tmp_path):
    with closing(open_store(tmp_path / "data", tmp_path / "config")) as store:
        yield store


@pytest.fixture
def eval_store(mail_db):
    store = open_eval_store(mail_db.data_dir, mail_db.config.config_dir)
    with store.batch() as conn:
        conn.execute(
            "INSERT INTO search_eval_question(id,question,answer_mail_ids,type,source)"
            " VALUES ('q','독립 합성 질문','[]','unresolved','user')"
        )
    yield store
    store.close()


def test_cli_writes_report_and_prints_summary(eval_store, monkeypatch, capsys, tmp_path):
    from mailmgr.app import qa, search_runtime

    runner = QaRunner(
        eval_store.data_dir,
        # 메인 호출과 답 점검 호출 두 번의 합이 1,234 · 1,000 · 56이다.
        lambda _: setup(tool("submit_answer", answer="", not_found=[]), per_call=TokenUsage(617, 500, 28)),
        config=eval_store.config,
    )

    class Runtime:
        def __init__(self, settings):
            pass

        def close(self):
            pass

        embedding = SimpleNamespace(query_ready=True)
        lease = None
        warmed = False

        def start_warmup(self):
            type(self).warmed = True

    monkeypatch.setattr(search_runtime, "SearchRuntime", Runtime)
    monkeypatch.setattr(qa, "build_runner", lambda *a, **kw: runner)
    monkeypatch.setattr(qa, "build_judge", lambda *a, **kw: lambda *args: pytest.fail("판정할 문항 없음"))
    report = tmp_path / "report.jsonl"
    cli.main(
        [
            "qa",
            "eval",
            "--data-dir",
            str(eval_store.data_dir),
            "--config-dir",
            str(eval_store.config.config_dir),
            "--report",
            str(report),
            "--sample",
            "1",
            "--seed",
            "1",
        ]
    )
    output = capsys.readouterr().out
    assert "출처 정확도" in output and "모름 비율" in output and "평균 시간" in output
    assert "판정 정확 해당 없음" in output and "판정 실패" not in output
    assert "독립 합성 질문" not in output
    assert Runtime.warmed  # 평가 전에 검색 모델을 미리 불러 둔다
    assert "토큰 입력 1,234 · 캐시 입력 1,000 · 출력 56" in output
    reported = json.loads(report.read_text(encoding="utf-8"))
    assert reported["turns"][0]["outcome"] == "unknown"
    assert reported["turns"][0]["tokens"] == {"input": 1234, "cached_input": 1000, "output": 56}
    assert persistence.get_eval(eval_store.writer)["questions"] == 1
    with closing(open_chat_store(eval_store.data_dir, eval_store.config.config_dir)) as chat:
        assert chat.writer.execute("SELECT count(*) FROM qa_turn").fetchone()[0] == 0


def test_cli_passes_judge_and_prints_judged_accuracy(eval_store, monkeypatch, capsys):
    from mailmgr.app import qa, search_runtime
    from mailmgr.features.qa import evaluation

    runner = QaRunner(eval_store.data_dir, lambda _: setup(), config=eval_store.config)

    class Runtime:
        lease = object()
        embedding = SimpleNamespace(query_ready=True)

        def __init__(self, settings):
            pass

        def close(self):
            pass

        def start_warmup(self):
            pass

    def judge(question, expected, answer):
        return True

    built = []
    seen = []

    def fake_evaluate(questions, run_once, **kwargs):
        seen.append(kwargs["judge"])
        base = dict(
            citation_correct=None,
            unknown=False,
            answer_correct=False,
            unknown_correct=None,
            seconds=1.0,
            calls=1,
            unsourced_units=0,
            research_over_two=0,
            failed=False,
        )
        summary = evaluation.summarize(
            [
                dict(base, judged_correct=True, judge_failed=False),
                dict(base, judged_correct=False, judge_failed=False),
                dict(base, judged_correct=None, judge_failed=True),
                dict(base, judged_correct=None, judge_failed=True),
            ]
        )
        return dict(summary, by_type={}, details=[])

    monkeypatch.setattr(search_runtime, "SearchRuntime", Runtime)
    monkeypatch.setattr(qa, "build_runner", lambda *a, **kw: runner)
    monkeypatch.setattr(qa, "build_judge", lambda *a, **kw: built.append(a) or judge)
    monkeypatch.setattr(evaluation, "evaluate", fake_evaluate)
    cli.main(
        [
            "qa",
            "eval",
            "--data-dir",
            str(eval_store.data_dir),
            "--config-dir",
            str(eval_store.config.config_dir),
        ]
    )
    output = capsys.readouterr().out
    # 채점은 `--rejudge`처럼 GPU 임대 없이 만든다(데이터 폴더·설정만).
    assert seen == [judge] and len(built[0]) == 2
    assert "판정 정확 50.0% (판정 실패 2건)" in output and "답변 정확" in output
    saved = persistence.get_eval(eval_store.writer)
    assert saved["judged_accuracy"] == 0.5 and saved["judge_failed"] == 2


def test_eval_api_passes_judge(mail_db, eval_store, monkeypatch):
    from mailmgr.features.qa import evaluation

    runner = QaRunner(eval_store.data_dir, lambda _: setup(), config=eval_store.config)
    seen = []

    def judge(question, expected, answer):
        return True

    def fake_evaluate(questions, run_once, *args, **kwargs):
        seen.append(kwargs["judge"])
        return dict(evaluation.summarize([]), by_type={}, details=[])

    monkeypatch.setattr(evaluation, "evaluate", fake_evaluate)
    app = FastAPI()
    app.include_router(make_router(lambda: mail_db, lambda: runner, lambda: judge))
    try:
        with TestClient(app) as client:
            assert client.post("/api/qa/eval", json={}).status_code == 200
            deadline = time.monotonic() + 3
            while not seen and time.monotonic() < deadline:
                time.sleep(0.01)
            assert seen == [judge]
            deadline = time.monotonic() + 3
            status = client.get("/api/qa/eval").json()
            while status["status"] != "done" and time.monotonic() < deadline:
                time.sleep(0.01)
                status = client.get("/api/qa/eval").json()
            assert status["result"]["judge_failed"] == 0 and "judged_accuracy" in status["result"]
    finally:
        runner.close()


def test_cli_invalid_resume_is_safe(eval_store, capsys):
    with pytest.raises(SystemExit) as error:
        cli.main(["qa", "eval", "--data-dir", str(eval_store.data_dir), "--resume"])
    assert error.value.code != 0
    assert "Traceback" not in capsys.readouterr().err


def test_summary_cli_rejudge_requires_qa_file_and_prints_summary(
    mail_db, eval_store, tmp_path, monkeypatch, capsys
):
    from features.qa.conftest import add_mail
    from mailmgr.app import qa
    from mailmgr.features.qa import evaluation, summary_scoring

    with mail_db.batch() as conn:
        add_mail(conn, 10)
        conn.execute("UPDATE mail SET internet_message_id='<m@x>' WHERE id=10")
    evidence = [dict(message_id="m1", location="body")]
    (tmp_path / "messages.jsonl").write_text('{"id":"m1","internet_message_id":"<m@x>"}\n', encoding="utf-8")
    qa_file = tmp_path / "qa.json"
    qa_file.write_text(
        json.dumps(
            [
                dict(
                    id="s",
                    type="thread_summary",
                    question="합성 질문",
                    answer="합성 모범 답",
                    must_contain=["키워드"],
                    evidence=evidence,
                    forbidden=[],
                    points=[
                        dict(text=f"요점 {i}", required=True, keywords=[f"값 {i}"], evidence=evidence)
                        for i in range(1, 6)
                    ],
                )
            ]
        ),
        encoding="utf-8",
    )
    path = tmp_path / "base.jsonl"
    row = dict(
        id="s",
        type="thread_summary",
        questions=["합성 질문"],
        turns=[dict(question="합성 질문", answer_md="값 1 값 2 값 3 동의어 [1](#cite-1)")],
        summary_units=[dict(n=1, text="값 1 값 2 값 3 동의어", mail_ids=[10])],
        score=dict(
            citation_correct=None,
            unknown=False,
            answer_correct=None,
            judged_correct=None,
            unknown_correct=None,
            seconds=1.0,
            calls=2,
            unsourced_units=0,
            research_over_two=0,
            failed=False,
        ),
    )
    path.write_text(json.dumps(row), encoding="utf-8")
    original = path.read_bytes()

    def judge(request):
        return summary_scoring.parse_summary_judgement(
            '{"points":[{"n":4,"covered":true,"line":1},{"n":5,"covered":false,"line":null}],"forbidden":[]}',
            request,
        )

    monkeypatch.setattr(
        qa, "build_judge", lambda *a, **kw: evaluation.Judges(lambda *_: False, summary_primary=judge)
    )
    monkeypatch.setattr(qa, "build_runner", lambda *a, **kw: pytest.fail("답변을 다시 받음"))
    args = [
        "qa",
        "eval",
        "--data-dir",
        str(eval_store.data_dir),
        "--config-dir",
        str(eval_store.config.config_dir),
        "--rejudge",
        str(path),
    ]
    with pytest.raises(SystemExit) as error:
        cli.main(args)
    assert error.value.code == 1
    destination = tmp_path / "base.rejudged-local.jsonl"
    assert not destination.exists()

    cli.main([*args, "--qa-file", str(qa_file)])
    assert path.read_bytes() == original
    scored = json.loads(destination.read_text(encoding="utf-8"))
    assert scored["score"]["summary_passed"] is True
    assert scored["score"]["summary_citation_accuracy"] == 1.0
    assert (
        "요약·정리 합격 1/1문항 · 요점 포함률 80.0% · 필수 요점 포함률 80.0% · 틀린 요점 0개"
        " · 요점 출처 일치 100.0%" in capsys.readouterr().out
    )
    assert persistence.get_eval(eval_store.writer) is None


@pytest.mark.timing
def test_eval_api_start_progress_stop(mail_db, eval_store):
    entered, release = threading.Event(), threading.Event()
    deps = setup(
        tool("submit_answer", answer="", not_found=[]), after_call=lambda: (entered.set(), release.wait(5))
    )
    runner = QaRunner(eval_store.data_dir, lambda _: deps, config=eval_store.config)
    app = FastAPI()
    app.include_router(make_router(lambda: mail_db, lambda: runner))
    try:
        with TestClient(app) as client:
            assert client.get("/api/qa/eval").json()["status"] == "idle"
            response = client.post("/api/qa/eval", json={})
            assert response.status_code == 200
            assert entered.wait(2)
            status = client.get("/api/qa/eval").json()
            assert status["status"] == "running" and status["total"] == 1 and status["done"] == 0
            assert client.post("/api/qa/eval", json={}).status_code == 409
            with pytest.raises(Busy):
                runner.start(None, "새 질문")
            began = time.monotonic()
            assert client.post("/api/qa/eval/stop").json()["status"] == "stopped"
            assert time.monotonic() - began < 1
            release.set()
            deadline = time.monotonic() + 3
            while runner.busy() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert not runner.busy()
            assert client.get("/api/qa/eval").json()["status"] == "stopped"
            assert persistence.get_eval(eval_store.writer)["questions"] == 0
    finally:
        release.set()
        runner.close()


def test_eval_api_completes_and_restores_last_result(mail_db, eval_store):
    unknown = tool("submit_answer", answer="", not_found=[])
    runner = QaRunner(
        eval_store.data_dir,
        lambda _: setup(unknown, {"quotes": [{"source": 1, "quote": BODY}]}, unknown),
        config=eval_store.config,
    )

    def client_for_router():
        app = FastAPI()
        app.include_router(make_router(lambda: mail_db, lambda: runner))
        return TestClient(app)

    try:
        with client_for_router() as client:
            assert client.post("/api/qa/eval", json={"sample": 0}).status_code == 422
            assert client.post("/api/qa/eval", json={}).status_code == 200
            deadline = time.monotonic() + 3
            status = client.get("/api/qa/eval").json()
            while status["status"] == "running" and time.monotonic() < deadline:
                time.sleep(0.01)
                status = client.get("/api/qa/eval").json()
            assert status["status"] == "done" and status["result"]["unknown_accuracy"] == 1
        with client_for_router() as client:
            result = client.get("/api/qa/eval").json()["result"]
            # 메인 호출 2회 + 자동 근거 찾기 1회 + 답 점검 1회
            assert result["questions"] == 1 and result["max_calls"] == 4
    finally:
        runner.close()


def test_eval_api_rejects_while_turn_running_and_hides_errors(mail_db, eval_store):
    entered, release = threading.Event(), threading.Event()
    deps = setup(
        tool("submit_answer", answer="", not_found=[]), after_call=lambda: (entered.set(), release.wait(5))
    )
    runner = QaRunner(eval_store.data_dir, lambda _: deps, config=eval_store.config)
    app = FastAPI()
    app.include_router(make_router(lambda: mail_db, lambda: runner))
    try:
        runner.start(None, "질문")
        assert entered.wait(2)
        with TestClient(app) as client:
            response = client.post("/api/qa/eval", json={})
            assert response.status_code == 409 and "실행 중" in response.json()["detail"]
            response = client.post("/api/qa/eval", json={"qa_file": "비밀-없는파일"})
            assert response.status_code == 422 and "비밀" not in response.text
    finally:
        release.set()
        runner.close()


@pytest.mark.parametrize(
    ("value", "expected"),
    [("nvidia:9", None), ("nvidia:auto", ("nvidia", 1, 16)), (" nv*:auto(2-8) ", ("nv*", 2, 8))],
)
def test_auto_lane_option_parses_name_and_range(value, expected):
    assert cli._qa_auto_lanes(value) == expected


@pytest.mark.parametrize(
    ("value", "message"),
    [("nvidia:auto,first", "하나에만"), ("nvidia:auto(0-4)", "1~16"), ("nvidia:auto(8-2)", "1~16")],
)
def test_auto_lane_option_rejects_mixing_and_bad_range(value, message):
    with pytest.raises(cli._QaEndpointSelectionError, match=message):
        cli._qa_auto_lanes(value)


def test_auto_lanes_log_changes_beside_report_and_judge_on_start_lanes(
    repeat_cli, eval_endpoints, tmp_path, monkeypatch, capsys
):
    from mailmgr.app import qa

    invoke, calls, _ = repeat_cli
    judged_on = []

    def judge(*args, **kwargs):
        judged_on.append(kwargs.get("endpoints"))

    monkeypatch.setattr(qa, "build_judge", judge)
    report = tmp_path / "R.jsonl"
    invoke("--endpoints", "first:auto(2-6)", "--report", report)
    assert len(calls) == 1
    assert judged_on == [("first",) * 4]
    log = (tmp_path / "R.lanes.log").read_text(encoding="utf-8").splitlines()
    assert log[0].endswith("first 시작 4칸")
    assert log[-1].startswith("칸 구간(first, 자동 2~6): 4칸 ") and log[-1].endswith("문항 1")
    assert "칸 구간(first, 자동 2~6)" in capsys.readouterr().out
    assert json.loads(report.read_text(encoding="utf-8"))["endpoint"] == "first"


def test_auto_lanes_are_only_for_qa_eval(eval_store):
    with pytest.raises(cli._QaEndpointSelectionError, match="qa eval"):
        cli._qa_answer_lanes("first:auto", eval_store.config)


def test_unexpected_failure_reports_exception_type_and_location_without_message(
    repeat_cli, tmp_path, monkeypatch, capsys
):
    from mailmgr.features.qa import evaluation

    invoke, _, _ = repeat_cli

    def broken(*args, **kwargs):
        raise KeyError("비밀 메일 본문")

    monkeypatch.setattr(evaluation, "finish", broken)
    with pytest.raises(SystemExit):
        invoke("--report", tmp_path / "R.jsonl")
    err = capsys.readouterr().err
    line = next(x for x in err.splitlines() if x.startswith("답변 평가에 실패했습니다"))
    assert "KeyError" in line and "test_qa_eval_cli.py" in line and "broken" in line
    assert "비밀 메일 본문" not in err
