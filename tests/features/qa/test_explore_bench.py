import json
import sqlite3
from dataclasses import replace
from inspect import signature

import pytest
from langchain_core.messages import HumanMessage

from features.qa.fakes import BODY, FakeLlm, FakeSearch, row, setup, tool
from mailmgr.app.cli import _print_explore_bench
from mailmgr.features.qa import evaluation, explore_bench
from mailmgr.features.qa.domain.limits import Budget
from mailmgr.features.qa.ports import Candidate, EvidenceResult, SearchOutcome, TokenUsage

EXCERPT = "합성 근거 본문입니다. 금액은 정확히 350원입니다."


def question(qid="a", *, kind="body", mails=(1, 5)):
    return evaluation.Question(
        qid, kind, (evaluation.QuestionTurn(f"질문 {qid}", mails, ("350원",), "합성 정답 설명"),)
    )


def load_fixture(tmp_path, select):
    path = tmp_path / "qa.json"
    path.write_text(
        json.dumps(
            [
                dict(id="a", type="unresolved", question="질문 A"),
                dict(id="b", type="unresolved", question="질문 B"),
            ]
        ),
        encoding="utf-8",
    )
    selection = tmp_path / "select.txt"
    selection.write_text(select, encoding="utf-8")
    with sqlite3.connect(":memory:") as conn:
        conn.execute("CREATE TABLE mail (id, internet_message_id, is_restored)")
        return explore_bench.load_questions(conn, [path], selection)


def test_select_ignores_blank_and_comment_lines(tmp_path):
    assert [q.id for q in load_fixture(tmp_path, "\n # 메모\n b \n\n")] == ["b"]


def test_select_rejects_number_missing_from_qa_files(tmp_path):
    with pytest.raises(ValueError, match="목록"):
        load_fixture(tmp_path, "a\nmissing\n")


def test_summary_types_are_always_excluded(monkeypatch):
    questions = [question(kind="thread_summary"), question("b", kind="vehicle_digest"), question("c")]
    monkeypatch.setattr(evaluation, "load_questions", lambda *args: questions)
    assert [q.id for q in explore_bench.load_questions(None, [], None)] == ["c"]


@pytest.mark.parametrize(
    ("mode", "task", "first_mail", "starts"),
    [
        ("bare", "질문 a", None, []),
        ("hint", "질문 a\n시작 메일 후보: 메일 2, 메일 3", 1, [1, 2, 3]),
    ],
)
def test_starts_from_distinct_ranked_mail_ids(monkeypatch, mode, task, first_mail, starts):
    deps = setup()
    candidates = tuple(Candidate(row(i), "mail", "mail_body", None, None, EXCERPT) for i in (1, 1, 2, 3, 4))
    search = FakeSearch(deps.read, [SearchOutcome(candidates, False)])
    deps = replace(deps, search=search)
    budget = Budget(time_limit_s=46)
    multiple_starts = "mail_ids" in signature(explore_bench.explore.explore).parameters

    def explore(actual, *, mail_id=None, mail_ids=(), **kwargs):
        if multiple_starts:
            assert actual == "질문 a" and list(mail_ids) == starts and mail_id is None
        else:
            assert actual == task and mail_id == first_mail and not mail_ids
        assert kwargs["budget"] is budget
        return EvidenceResult()

    monkeypatch.setattr(explore_bench.explore, "explore", explore)
    result = explore_bench.explore_question(question().turns[0], mode, deps, budget, lambda: None)
    assert result["start_mail_ids"] == starts
    assert [query for query, _ in search.calls] == (["질문 a"] if mode == "hint" else [])


@pytest.fixture
def fake_explore(monkeypatch):
    def install(*mail_ids, fail=False):
        def explore(task, *, deps, ledger, **kwargs):
            deps.llm.call("qa_explore", [HumanMessage(task)])
            if fail:
                raise RuntimeError("실패한 공급자 응답")
            entries = tuple(
                ledger.add_chunk(i, EXCERPT, header={"subject": "합성 제목"}, part=f"part_{n}")
                for n, i in enumerate(mail_ids)
            )
            trace = dict(calls=1, end="report_after_cap", capped=True, tools=[{}, {"hits": 0, "error": True}])
            return EvidenceResult(entries, note="합성 메모", trace=trace)

        monkeypatch.setattr(explore_bench.explore, "explore", explore)

        def run(collect):
            return collect(setup({}, per_call=TokenUsage(42, 3, 7)), Budget(), lambda: None)

        return run

    return install


def answer(questions, run, report, **kwargs):
    return explore_bench.answer_all(questions, run, mode="bare", repeat=1, report=report, **kwargs)


def judge(batch, *responses):
    model = FakeLlm(*responses)

    def classify(payload, has_answer):
        result = model.call("qa_eval_judge", [HumanMessage(payload)])
        return explore_bench.parse_judgement(result.text, has_answer)

    explore_bench.judge_pending_rows(batch, explore_bench.BenchJudges(classify))
    return [json.loads(messages[0].text) for _, messages, _, _ in model.calls]


def rows(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_history_survives_report_judging_and_stays_out_of_screen_summary(tmp_path, capsys):
    path = tmp_path / "R.jsonl"
    marker = "보고서 전용 합성 이력"

    def run(collect):
        deps = setup(
            tool("sh", command=f"echo '{marker}'; cat mails/2026-11/m-000001.md"),
            tool(
                "report",
                quotes=[{"source": 1, "quote": BODY}, {"source": 2, "quote": "원문에 없는 합성 인용"}],
                note="",
            ),
            tool("report", quotes=[{"source": 2, "quote": BODY}], note=""),
        )
        return collect(deps, Budget(), lambda: None)

    batch = answer([question()], run, path)
    (pending,) = rows(path)
    judge(batch, {"verdict": "sufficient", "reason": "합성 채점"})
    (reported,) = rows(path)
    assert reported["verdict"] == "sufficient" and reported["history"] == pending["history"]
    assert reported["history"][1]["tool"] == "sh" and marker in reported["history"][1]["output"]
    assert reported["history"][-1] == {"end": "report"}
    assert "history" not in reported["trace"]
    result = explore_bench.finish(batch)
    assert result["rejected_quotes"] == result["by_type"]["body"]["rejected_quotes"] == 2
    assert result["report_retries"] == result["by_type"]["body"]["report_retries"] == 1
    assert result["sh_calls"] == result["by_type"]["body"]["sh_calls"] == 1
    assert explore_bench.aggregate([result, result])["report_retries"] == {"mean": 1, "min": 1, "max": 1}
    _print_explore_bench(result)
    screen = capsys.readouterr()
    assert "인용 거부 2" in screen.out and "다시 보고 1" in screen.out
    assert marker not in screen.out + screen.err


def test_without_reported_evidence_the_judge_is_skipped(fake_explore, tmp_path):
    report = tmp_path / "R.jsonl"
    batch = answer([question(), question("b", mails=())], fake_explore(), report)
    assert judge(batch) == []
    assert [r["verdict"] for r in rows(report)] == ["none", "clean"]
    assert not any("judge_input" in r for r in rows(report))


@pytest.mark.parametrize("verdict", ["clean", "misleading"])
def test_unresolved_question_uses_its_own_verdicts(fake_explore, tmp_path, verdict):
    report = tmp_path / "R.jsonl"
    batch = answer([question(kind="unresolved", mails=())], fake_explore(4), report)
    judge(batch, {"verdict": verdict, "reason": "합성 판정"})
    assert rows(report)[0]["verdict"] == verdict
    with pytest.raises(ValueError):
        explore_bench.parse_judgement('{"verdict":"sufficient","reason":"합성 이유"}', False)


def test_overlap_counts_distinct_reported_mails(fake_explore, tmp_path):
    report = tmp_path / "R.jsonl"
    batch = answer([question()], fake_explore(5, 5, 8), report)
    judge(batch, {"verdict": "partial", "reason": "합성 판정"})
    result = rows(report)[0]
    assert result["reported_evidence"] == [1, 2, 3]
    assert result["reported_mail_ids"] == [5, 8]
    assert result["overlap_count"] == 1
    assert result["overlap"] is True


def test_judge_failure_is_excluded_from_denominators_and_keeps_payload(fake_explore, tmp_path, monkeypatch):
    monkeypatch.setattr(evaluation, "JUDGE_RETRY_DELAYS", (0, 0))
    report = tmp_path / "R.jsonl"
    batch = answer([question(), question("b")], fake_explore(1), report)
    pending = [r["judge_input"] for r in rows(report)]
    invalid = {"verdict": "clean", "reason": "해당 없음"}
    used = judge(batch, invalid, invalid, invalid, {"verdict": "sufficient", "reason": "충분"})
    assert len(used) == 4
    assert [r["verdict"] for r in rows(report)] == ["judge_failed", "sufficient"]
    assert [r["judge_input"] for r in rows(report)] == pending
    result = explore_bench.finish(batch)
    assert result["judge_failed"] == 1
    assert result["sufficient_rate"] == 1
    assert result["by_type"]["body"]["sufficient_rate"] == 1


def test_resume_judges_pending_line_without_rerunning_explore(fake_explore, tmp_path):
    report = tmp_path / "R.jsonl"
    questions = [question()]
    answer(questions, fake_explore(1), report)
    assert EXCERPT in rows(report)[0]["judge_input"]

    def unexpected(*args):
        pytest.fail("저장된 문항을 다시 읽었습니다")

    batch = answer(questions, unexpected, report, resume=True)
    seen = judge(batch, {"verdict": "sufficient", "reason": "합성 판정"})
    assert seen == [
        {
            "question": "질문 a",
            "answer": "합성 정답 설명",
            "must_contain": ["350원"],
            "has_answer_evidence": True,
            "evidence": f'[1] {{"subject": "합성 제목"}}\n{EXCERPT}',
        }
    ]
    report_row = rows(report)[0]
    assert report_row["judge_by"] == "local"
    assert report_row["note"] == "합성 메모"
    assert report_row["llm_calls"] == 1
    assert report_row["tokens"] == {"input": 42, "cached_input": 3, "output": 7}
    assert json.loads(report_row["judge_input"]) == seen[0]
    assert judge(answer(questions, unexpected, report, resume=True)) == []
    del report_row["judge_input"]  # 보존을 시작하기 전에 판정한 보고서도 재개할 수 있다.
    report.write_text(json.dumps(report_row, ensure_ascii=False) + "\n", encoding="utf-8")
    assert judge(answer(questions, unexpected, report, resume=True)) == []


def test_explore_failure_keeps_token_and_call_costs(fake_explore, tmp_path):
    report = tmp_path / "R.jsonl"
    batch = answer([question()], fake_explore(fail=True), report)
    assert judge(batch) == []
    result = rows(report)[0]
    assert result["verdict"] == "failed" and result["failed"]
    assert result["llm_calls"] == 1 and result["tokens"]["input"] == 42
    assert "실패한 공급자 응답" not in report.read_text(encoding="utf-8")


def test_repeats_aggregate_per_run_rates_and_types(fake_explore, tmp_path):
    questions = [question(), question("b", kind="same_attachment")]
    first = answer(questions, fake_explore(1), tmp_path / "first.jsonl")
    judge(first, {"verdict": "sufficient", "reason": "A"}, {"verdict": "partial", "reason": "B"})
    second = answer(questions, fake_explore(), tmp_path / "second.jsonl")
    result = explore_bench.aggregate([explore_bench.finish(first), explore_bench.finish(second)])
    assert result["sufficient_rate"] == {"mean": 0.25, "min": 0.0, "max": 0.5}
    assert result["sufficient_or_partial_rate"]["mean"] == 0.5
    assert result["overlap_rate"]["mean"] == 0.5
    assert result["by_type"]["body"]["sufficient_rate"] == {"mean": 0.5, "min": 0.0, "max": 1.0}
    assert result["by_type"]["same_attachment"]["sufficient_rate"]["max"] == 0
    assert result["tool_errors"]["mean"] == result["zero_hits"]["mean"] == result["capped"]["mean"] == 2


def test_explore_steps_override_is_scoped_and_validated():
    original = explore_bench.explore.EXPLORE_STEPS
    with explore_bench.explore_steps(20):
        assert explore_bench.explore.EXPLORE_STEPS == 20
        assert explore_bench._empty_row(question().turns[0])["explore_steps"] == 20
    assert original == explore_bench.explore.EXPLORE_STEPS
    with explore_bench.explore_steps(None):
        assert original == explore_bench.explore.EXPLORE_STEPS
    with pytest.raises(ValueError), explore_bench.explore_steps(0):
        pass


def test_benchmark_counts_image_tool_calls_and_questions(tmp_path):
    from mailmgr.core.llm.gateway import LlmResult
    from mailmgr.features.qa.ports import FileRef

    q = question(kind="image_only")
    deps = setup(
        tool("ask_image", mail_id=1, question="금액은?"),
        LlmResult("이미지 1: 금액은 350원입니다.\n이미지 2: 이 이미지에 없음", 1, "fake", "fake"),
        tool("report", quotes=[], note=""),
    )
    deps.read.mails[1] = replace(
        deps.read.mails[1],
        files=tuple(FileRef(f"hash{i}", i, f"그림 {i}", "image", True, None) for i in (1, 2)),
    )

    def run(task):
        return task(deps, Budget(), lambda: None)

    batch = answer([q], run, tmp_path / "report.jsonl")
    row = batch.rows[q.id]
    assert row["reported_evidence"] == [1] and row["reported_mail_ids"] == [1]
    assert row["llm_calls"] == 3
    result = explore_bench.finish(batch)
    for group in (result, result["by_type"]["image_only"]):
        assert group["ask_image_calls"] == 1 and group["image_questions"] == 2


def test_benchmark_collects_attachment_evidence_and_counts_calls(tmp_path, capsys):
    q = question(kind="same_attachment")
    call = tool("find_attachment", name="보고서")
    deps = setup(call, call, tool("report", quotes=[], note=""))

    def run(task):
        return task(deps, Budget(), lambda: None)

    batch = answer([q], run, tmp_path / "report.jsonl")
    row = batch.rows[q.id]
    assert row["reported_evidence"] == [1, 2] and row["reported_mail_ids"] == [1]
    assert row["history"] and row["judge_input"]
    assert deps.read.attachment_calls == [("보고서", False, 20)]
    assert row["trace"]["tools"][1]["repeated"]
    result = explore_bench.finish(batch)
    for group in (result, result["by_type"]["same_attachment"]):
        assert group["find_attachment_calls"] == 2
    _print_explore_bench(result)
    assert "find_attachment 호출 2" in capsys.readouterr().out


def test_benchmark_records_interim_and_final_reports_after_rebuilding(tmp_path, capsys):
    q = question()
    path = "mails/2026-11/m-000001.md"
    header = f"제목: {row().subject}"
    from .test_explore import _explore_limit

    deps = setup(
        tool("sh", command=f"cat {path}"),
        tool("report", quotes=[{"source": 2, "quote": BODY}], note="합성 중간"),
        tool("sh", command="cat " + "가" * 20000),
        tool("report", quotes=[{"source": 1, "quote": header}], note=""),
        input_chars=_explore_limit(1200),
        per_call=TokenUsage(250, 100, 50),
    )
    original = deps.read.mails[1]
    deps.read.mails[1] = replace(original, body=BODY + "\n" + "가" * 1200)

    report = tmp_path / "report.jsonl"
    batch = answer([q], lambda task: task(deps, Budget(), lambda: None), report)
    saved = json.loads(report.read_text(encoding="utf-8"))
    assert saved["reported_evidence"] == [1, 2]
    folds = sum("fold" in event for event in saved["history"])
    assert saved["fold_count"] == folds > 0
    assert saved["trace"]["interim_registered_quotes"] == 1
    assert saved["trace"]["rebuild_count"] == 2
    assert [e["interim_skipped"] for e in saved["history"] if "interim_skipped" in e] == [
        "minimum_view_too_long"
    ]
    assert saved["tokens"] == {"input": 1000, "cached_input": 400, "output": 200}
    assert sum(e["tokens"]["cached_input"] for e in saved["history"] if "call" in e) == 400
    result = explore_bench.finish(batch)
    for group in (result, result["by_type"]["body"]):
        assert group["interim_reports"] == group["interim_registered_quotes"] == 1
        assert group["report_registered_quotes"] == 1
        assert group["rebuild_count"] == 2 and group["fold_count"] == folds
        assert group["cache_hit_rate"] == 0.4
    _print_explore_bench(result)
    output = capsys.readouterr().out
    assert all(
        label in output
        for label in (
            "중간 보고 호출 1",
            "중간 보고 등록 인용 1",
            "최종 보고 등록 인용 1",
            "대화 정리 2",
            f"최후 접기 {folds}",
            "캐시 적중률 40.0%",
        )
    )


def test_benchmark_cache_hit_rate_is_weighted_by_input_tokens():
    common = dict(trace={}, history=[], llm_calls=1, seconds=0.1, note="", failed=False, verdict=None)
    rows = [
        dict(common, tokens={"input": 90, "cached_input": 45}),
        dict(
            common,
            tokens={"input": 10},
            history=[
                {"fold": 3},
                {
                    "report": [
                        {"registered": 1, "reason": None},
                        {"registered": 1, "reason": None, "duplicate": True},
                    ]
                },
            ],
        ),
    ]
    result = explore_bench._metrics(rows)
    assert result["cache_hit_rate"] == 0.45
    assert result["fold_count"] == result["report_registered_quotes"] == 1
    assert result["interim_reports"] == result["interim_registered_quotes"] == result["rebuild_count"] == 0
    assert explore_bench._metrics([])["cache_hit_rate"] is None


def test_explore_bench_resumes_and_rejudges_legacy_step_limit(fake_explore, tmp_path):
    report = tmp_path / "old.jsonl"
    questions = [question()]
    answer(questions, fake_explore(), report)
    row = rows(report)[0]
    row["reader_steps"] = row.pop("explore_steps")
    report.write_text(json.dumps(row) + "\n", encoding="utf-8")
    batch = answer(questions, lambda _: pytest.fail("rerun"), report, resume=True)
    assert batch.rows["a"]["explore_steps"] == row["reader_steps"]
    out, metrics = explore_bench.rejudge_report(
        report, explore_bench.BenchJudges(lambda *_: pytest.fail("judge"))
    )
    assert metrics["questions"] == 1 and rows(out)[0]["explore_steps"] == row["reader_steps"]
    assert "reader_steps" in rows(report)[0]
