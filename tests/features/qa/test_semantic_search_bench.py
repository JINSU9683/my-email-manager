import json
from dataclasses import replace

import pytest
from langchain_core.messages import HumanMessage

from features.qa.fakes import BODY, FakeLlm, row, setup
from mailmgr.app import cli
from mailmgr.features.qa import evaluation, explore_bench, semantic_search_bench
from mailmgr.features.qa.domain.limits import Budget
from mailmgr.features.qa.ports import Candidate, FileRef, SearchOutcome, TokenUsage


def question(qid="a", *, kind="body", mails=(1,)):
    return evaluation.Question(
        qid, kind, (evaluation.QuestionTurn("합성 질문", mails, ("11월 20일",), "합성 정답 설명"),)
    )


def report_rows(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_load_conditions_drops_old_args(tmp_path):
    report = tmp_path / "old.jsonl"
    process = dict(
        steps=[dict(tool="semantic_search", conditions=dict(query="합성 질의", variants=["변형"]))],
        searched=[dict(query="합성 질의", people=["합성 인물"])],
    )
    empty = dict(steps=[dict(tool="semantic_search", conditions=dict(query="둘째", variants=[], people=[]))])
    rows = [dict(id=qid, turns=[dict(process=p)]) for qid, p in (("a", process), ("b", empty))]
    report.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")

    loaded = semantic_search_bench.load_conditions([report, report])

    assert set(loaded) == {"a", "b"}
    assert all({"variants", "people"}.isdisjoint(replay.conditions) for replay in loaded.values())
    assert sum(replay.dropped_variants for replay in loaded.values()) == 1
    assert sum(replay.dropped_people for replay in loaded.values()) == 1


def test_old_conditions_keep_attachments_true(tmp_path):
    report = tmp_path / "old.jsonl"
    step = dict(tool="semantic_search", conditions=dict(query="옛 검색어"))
    row = dict(id="a", turns=[dict(process=dict(steps=[step]))])
    report.write_text(json.dumps(row) + "\n", encoding="utf-8")
    replay = semantic_search_bench.load_conditions([report])["a"]
    assert replay.conditions["in_attachments"] is True

    grade = {"quotes": [dict(source=1, quote=BODY)]}
    for expected, conditions in ((True, replay), (False, None)):
        deps = setup(grade)
        result = semantic_search_bench.find_question(
            question().turns[0], deps, Budget(), lambda: None, replay=conditions
        )
        assert deps.search.calls[0][1]["in_attachments"] is expected
        assert result["conditions"]["in_attachments"] is expected
        assert result["reported_mail_ids"] == [1]


def test_load_conditions_replays_new_people_args(tmp_path):
    report = tmp_path / "new.jsonl"
    args = dict(query="새 검색어", sender="!me", recipient="김", to="김", in_attachments=False)
    step = dict(tool="semantic_search", conditions=args)
    row = dict(id="a", turns=[dict(process=dict(steps=[step]))])
    report.write_text(json.dumps(row) + "\n", encoding="utf-8")
    replay = semantic_search_bench.load_conditions([report])["a"]
    deps = setup({"quotes": [dict(source=1, quote=BODY)]})

    result = semantic_search_bench.find_question(
        question().turns[0], deps, Budget(), lambda: None, replay=replay
    )

    assert (deps.read.queries[0].sender, deps.read.queries[0].recipient, deps.read.queries[0].to) == (
        "!me",
        "김",
        "김",
    )
    assert result["reported_mail_ids"] == [1]
    assert result["conditions"]["in_attachments"] is False


def test_uses_first_recorded_semantic_search_and_defaults_when_missing(tmp_path):
    report = tmp_path / "eval.jsonl"
    replay = dict(
        query="검색어",
        variants=["변형"],
        date_from="2026-01-01",
        date_to="2026-01-02",
        people=["합성 인물"],
        in_attachments=False,
    )
    process = dict(
        steps=[
            dict(tool="plan", conditions={}),
            dict(tool="grep", conditions={"text": "합성"}),
            dict(tool="semantic_search", conditions=dict(query="검색어", variants=["변형"])),
            dict(tool="semantic_search", conditions=dict(query="두 번째")),
        ],
        searched=[
            dict(tool="grep", text="합성"),
            replay,
            dict(query="내부 재검색"),
            dict(query="두 번째"),
        ],
    )
    report.write_text(
        json.dumps(dict(id="a", turns=[dict(process=process), dict(process={})])) + "\n", encoding="utf-8"
    )
    other = tmp_path / "eval2.jsonl"
    other.write_text(
        json.dumps(dict(id="b", turns=[dict(process={}), dict(process=process)]))
        + "\n"
        + json.dumps(dict(id="c", turns=[dict(process=process)]))
        + "\n",
        encoding="utf-8",
    )
    conditions = semantic_search_bench.load_conditions([report, other])
    assert set(conditions) == {"a", "c"}
    assert conditions["c"].source == str(other)

    for qid, expected in (
        ("a", replay),
        (
            "b",
            dict(query="합성 질문", date_from=None, date_to=None, in_attachments=False),
        ),
    ):
        deps = setup({"quotes": []})
        result = semantic_search_bench.find_question(
            question(qid).turns[0], deps, Budget(), lambda: None, replay=conditions.get(qid)
        )
        query, kwargs = deps.search.calls[0]
        assert query == expected["query"]
        for name in ("date_from", "date_to", "in_attachments"):
            assert kwargs[name] == expected[name]
        assert result["conditions_source"] == (str(report) if qid == "a" else "default")


def test_condition_values_are_left_as_recorded_when_searched_is_missing(tmp_path):
    report = tmp_path / "eval.jsonl"
    first = dict(query="합성 첫 검색어", variants=["변형"], in_attachments=False, people=["합성 인물"])
    report.write_text(
        json.dumps(
            dict(
                id="a",
                turns=[
                    dict(
                        process=dict(
                            steps=[
                                dict(tool="semantic_search", conditions=first),
                                dict(tool="semantic_search", conditions={}),
                            ]
                        )
                    )
                ],
            )
        )
        + "\n",
        encoding="utf-8",
    )
    replay = semantic_search_bench.load_conditions([report])["a"]
    deps = setup({"quotes": []})
    semantic_search_bench.find_question(question().turns[0], deps, Budget(), lambda: None, replay=replay)
    query, kwargs = deps.search.calls[0]
    assert query == first["query"]
    assert kwargs["in_attachments"] is False
    assert kwargs["mail_ids"] is None


def test_benchmark_matches_restored_candidates_and_registered_evidence():
    candidates = tuple(Candidate(row(i), "mail", "mail_body", None, None, BODY) for i in (2, 1))
    turn = replace(question().turns[0], evidence_aliases={2: {1}})
    deps = setup(
        {"quotes": [dict(source=1, quote="납품은 11월 20일로 확정되었습니다.")]},
        outcomes=[SearchOutcome(candidates, False)],
    )
    deps.read.mails[2] = replace(deps.read.mails[1], row=row(2))
    result = semantic_search_bench.find_question(turn, deps, Budget(), lambda: None)
    assert result["first_gold_rank"] == 1
    assert result["strict_first_gold_rank"] == 2
    assert result["gold_candidates"] == 1
    assert result["overlap"] and result["overlap_count"] == 1
    assert not result["strict_overlap"]


def test_stage_metrics_failure_classification_and_rejudge(tmp_path, capsys):
    report = tmp_path / "bench.jsonl"
    candidates = tuple(Candidate(row(i), "mail", "mail_body", None, None, BODY) for i in (2, 1, 1))
    unrelated = SearchOutcome(candidates[:1], False)
    ranked = SearchOutcome(candidates, False)
    match = dict(source=2, quote="납품은 11월 20일로 확정되었습니다.")
    rejected = dict(source=2, quote="합성 거부 인용")
    partial = {"verdict": "partial", "reason": "합성 판정"}
    sufficient = {"verdict": "sufficient", "reason": "합성 판정"}
    fixtures = iter(
        [
            setup({"quotes": []}, {"quotes": []}, outcomes=[unrelated, unrelated]),
            setup({"quotes": []}, {"quotes": []}, outcomes=[ranked, ranked]),
            setup({"quotes": [rejected]}, {"quotes": []}, {"quotes": []}, outcomes=[ranked, ranked]),
            setup(
                dict(quotes=[], new_query="합성 고친 질의"),
                {"quotes": [match]},
                outcomes=[unrelated, ranked],
                per_call=TokenUsage(42, 3, 7),
            ),
            setup({"quotes": [match]}, outcomes=[ranked]),
        ]
    )
    questions = [question(str(i), kind="other" if i == 4 else "body") for i in range(5)]

    def run(task):
        return task(next(fixtures), Budget(), lambda: None)

    batch = semantic_search_bench.answer_all(questions, run, repeat=1, report=report)

    def unexpected(*args):
        pytest.fail("저장된 문항의 근거 찾기를 다시 실행했습니다")

    batch = semantic_search_bench.answer_all(questions, unexpected, repeat=1, report=report, resume=True)
    model = FakeLlm(partial, sufficient)

    def judge(payload, known):
        return explore_bench.parse_judgement(model.call("qa_eval_judge", [HumanMessage(payload)]).text, known)

    semantic_search_bench.judge_pending_rows(batch, explore_bench.BenchJudges(judge))
    saved = report_rows(report)
    assert [r["failure_stage"] for r in saved] == [
        "search_miss",
        "grader_dropped",
        "quote_rejected",
        "insufficient",
        None,
    ]
    rerun = saved[3]
    assert rerun["first_round_hit"] is False and rerun["any_round_hit"] is True
    assert rerun["first_gold_rank"] == 2
    assert rerun["gold_candidates"] == 2 and rerun["gold_relevant"] == 1
    assert rerun["gold_registered"] == rerun["overlap_count"] == 1
    assert rerun["strategies"] == ["rewrite"] and rerun["would_explore"] is False
    assert rerun["llm_calls"] == 2 and rerun["tokens"]["input"] == 84
    assert saved[2]["rejected_quotes"] == 1 and saved[2]["would_explore"] is True
    assert saved[2]["history"][2]["register"]["quote"] == "합성 거부 인용"
    assert BODY.split(".")[0] in json.loads(rerun["judge_input"])["evidence"]
    metrics = semantic_search_bench.finish(batch)
    for key, expected in dict(
        sufficient_rate=0.2,
        first_round_hit_rate=0.6,
        any_round_hit_rate=0.8,
        avg_first_gold_rank=2,
        gold_kept_rate=0.25,
        gold_registered=2,
        rejected_quotes=1,
        overlap_rate=0.4,
        retry_rate=0.8,
        rewrites=1,
        would_explore_rate=0.6,
        search_miss=1,
        grader_dropped=1,
        quote_rejected=1,
        insufficient=1,
    ).items():
        assert metrics[key] == pytest.approx(expected), key
    assert metrics["by_type"]["other"]["sufficient_rate"] == 1
    cli._print_semantic_search_bench(metrics)
    assert not any(marker in capsys.readouterr().out for marker in ("합성 거부 인용", "합성 정답 설명", BODY))

    model.responses.extend([sufficient, partial])
    out, rescored = semantic_search_bench.rejudge_report(report, explore_bench.BenchJudges(judge))
    assert out != report and report_rows(report) == saved
    new = report_rows(out)
    assert [r["failure_stage"] for r in new] == [
        "search_miss",
        "grader_dropped",
        "quote_rejected",
        None,
        "insufficient",
    ]
    assert [r["history"] for r in new] == [r["history"] for r in saved]
    assert [r.get("judge_input") for r in new] == [r.get("judge_input") for r in saved]
    aggregate = explore_bench.aggregate([metrics, rescored])
    assert aggregate["sufficient_rate"] == dict(mean=0.2, min=0.2, max=0.2)
    assert aggregate["by_type"]["other"]["sufficient_rate"] == dict(mean=0.5, min=0.0, max=1.0)


def test_resume_rejects_changed_search_conditions_or_explore_mode(tmp_path):
    report = tmp_path / "bench.jsonl"
    questions = [question()]
    kwargs = dict(repeat=1, report=report)
    semantic_search_bench.answer_all(
        questions, lambda task: task(setup({"quotes": []}), Budget(), lambda: None), **kwargs
    )
    with pytest.raises(ValueError, match="현재 실행"):
        semantic_search_bench.answer_all(questions, lambda _: {}, with_explore=True, resume=True, **kwargs)

    replay = semantic_search_bench.ReplayedConditions(
        "eval.jsonl",
        dict(
            query="바뀐 검색어",
            date_from=None,
            date_to=None,
            sender=None,
            recipient=None,
            to=None,
            in_attachments=True,
        ),
    )
    with pytest.raises(ValueError, match="현재 실행"):
        semantic_search_bench.answer_all(
            questions, lambda _: {}, replayed={"a": replay}, resume=True, **kwargs
        )


def test_benchmark_preserves_events_and_cost_for_a_failed_provider_call():
    deps = setup(RuntimeError("화면에 표시하면 안 되는 합성 오류"), per_call=TokenUsage(42, 3, 7))
    result = semantic_search_bench.find_question(question().turns[0], deps, Budget(), lambda: None)
    assert result["verdict"] == "failed" and "judge_input" not in result
    search, grade, end = result["history"]
    assert search["search"] == 1
    assert grade["status"] == "failed" and grade["error"] == "RuntimeError"
    assert grade["tokens"] == result["tokens"] == dict(input=42, cached_input=3, output=7)
    assert end == dict(end="failed", error="RuntimeError")
    assert "화면에 표시하면 안 되는 합성 오류" not in json.dumps(result, ensure_ascii=False)


def test_optional_reader_fallback_supplies_final_evidence_and_stays_in_nested_history():
    from features.qa.fakes import tool

    deps = setup(
        {"quotes": []},
        {"quotes": []},
        tool("sh", command="cat mails/2026-11/m-000001.md"),
        tool("report", quotes=[dict(source=2, quote=BODY)], note=""),
        outcomes=[SearchOutcome((), False)] * 2,
    )
    result = semantic_search_bench.find_question(
        question().turns[0], deps, Budget(), lambda: None, with_explore=True
    )
    assert result["would_explore"] and result["strategies"] == ["relax", "explore"]
    assert not result["any_round_hit"] and result["gold_registered"] == 0
    assert result["reported_mail_ids"] == [1] and result["overlap"]
    assert json.loads(result["judge_input"])["evidence"]
    assert result["history"][-2]["explore"][-1] == {"end": "report"}
    assert result["history"][-1] == {"end": "explore"}


def test_malformed_grade_is_a_stage_not_a_run_failure(tmp_path):
    from mailmgr.core.llm import LlmResult

    report = tmp_path / "bench.jsonl"
    ranked = SearchOutcome((Candidate(row(1), "mail", "mail_body", None, None, BODY),), False)
    deps = setup(
        LlmResult('{"quotes": [{"source": 1, "quote": "잘린', 1, "fake", "fake"),
        outcomes=[ranked],
    )

    batch = semantic_search_bench.answer_all(
        [question()], lambda task: task(deps, Budget(), lambda: None), repeat=1, report=report
    )
    semantic_search_bench.judge_pending_rows(
        batch, explore_bench.BenchJudges(lambda payload, known: pytest.fail("판정 호출"))
    )
    saved = report_rows(report)[0]
    assert saved["failed"] is False
    assert saved["verdict"] == "none"
    assert saved["failure_stage"] == "grade_invalid"
    assert next(e for e in saved["history"] if "grade" in e)["error"] == "invalid_grade"
    assert semantic_search_bench.finish(batch)["grade_invalid"] == 1


def test_answer_chunk_sent_and_gold_candidate_kept_by_any_source():
    from mailmgr.features.qa.ports import Passage

    gold = Candidate(row(1), "mail", "mail_body", None, None, "문서에 자세한 내용을 적었습니다.")
    answer = Passage(row(1), "image", "image_text", None, "image", BODY)
    non_gold = Candidate(row(2), "mail", "mail_body", None, None, BODY)

    def run(candidate, quotes):
        deps = setup({"quotes": quotes}, outcomes=[SearchOutcome((candidate, non_gold), False)])
        return semantic_search_bench.find_question(question().turns[0], deps, Budget(), lambda: None)

    missing = run(gold, [{"source": 2, "quote": BODY}])
    assert missing["gold_sent_candidates"] == 1 and missing["gold_sent_chunks"] == 1
    assert missing["gold_relevant"] == 0 and missing["gold_answer_sent"] is False
    missing["verdict"] = "none"
    semantic_search_bench._classify(missing)
    assert missing["failure_stage"] == "answer_not_sent"

    kept = run(
        Candidate(gold.row, gold.owner_kind, gold.part, None, None, gold.text, other_chunks=(answer,)),
        [{"source": 2, "quote": BODY}, {"source": 2, "quote": BODY}],
    )
    assert kept["gold_sent_chunks"] == 2
    assert kept["gold_relevant"] == 1 and kept["gold_answer_sent"] is True


def test_benchmark_counts_header_answer_sent_with_body_source():
    turn = replace(question().turns[0], must_contain=("합성 검수 증명서.pdf",))
    header = "첨부: 합성 검수 증명서.pdf"
    deps = setup({"quotes": [{"source": 1, "quote": header}]})
    mail = deps.read.mails[1]
    deps.read.mails[1] = replace(
        mail, files=(FileRef("pdf", 7, "합성 검수 증명서.pdf", "attachment", True, None),)
    )

    result = semantic_search_bench.find_question(turn, deps, Budget(), lambda: None)

    (candidate,) = result["history"][0]["candidates"]
    (chunk,) = candidate["chunks"]
    assert header in chunk["header"]
    assert result["gold_answer_sent"] is True
    assert result["gold_sent_chunks"] == result["gold_relevant"] == result["gold_registered"] == 1


def test_rejudge_reads_pre_report_grader_history(tmp_path):
    path = tmp_path / "legacy.jsonl"
    batch = semantic_search_bench.answer_all(
        [question()],
        lambda task: task(setup({"quotes": [{"source": 1, "quote": BODY}]}), Budget(), lambda: None),
        repeat=1,
        report=path,
    )
    row_data = batch.rows["a"]
    for key in (
        "gold_sent_candidates",
        "gold_sent_chunks",
        "gold_answer_sent",
        "report_retries",
        "retry_registered_quotes",
    ):
        row_data.pop(key)
    row_data["history"] = [
        dict(search=1, candidates=[dict(rank=1, mail_id=1, text=BODY, sent_chars=len(BODY))]),
        dict(register=dict(n=1, relevant=True, registered=1, reason=None)),
        dict(end="found"),
    ]
    path.write_text(json.dumps(row_data, ensure_ascii=False) + "\n", encoding="utf-8")
    out, metrics = semantic_search_bench.rejudge_report(
        path, explore_bench.BenchJudges(lambda *_: explore_bench.BenchJudgement("sufficient", "합성 판정"))
    )
    assert report_rows(out)[0]["history"] == row_data["history"]
    assert metrics["gold_kept_rate"] == 1 and metrics["gold_answer_sent_rate"] is None
    assert metrics["report_retries"] == metrics["retry_registered_quotes"] == 0


def test_benchmark_counts_report_retries_and_new_quotes(tmp_path):
    first = dict(quotes=[dict(source=1, quote="원문에 없는 합성 인용")])
    retry = dict(quotes=[dict(source=1, quote=BODY), dict(source=1, quote=BODY)])
    batch = semantic_search_bench.answer_all(
        [question()],
        lambda task: task(setup(first, retry), Budget(), lambda: None),
        repeat=1,
        report=tmp_path / "retry.jsonl",
    )

    (saved,) = report_rows(tmp_path / "retry.jsonl")
    assert saved["search_rounds"] == 1 and saved["llm_calls"] == 2
    assert saved["report_retries"] == 1 and saved["retry_registered_quotes"] == 1
    assert saved["rejected_quotes"] == 1 and saved["gold_registered"] == 1
    metrics = semantic_search_bench.finish(batch)
    assert metrics["report_retries"] == 1 and metrics["retry_registered_quotes"] == 1


def test_output_limit_is_a_grade_stage_not_a_run_failure(tmp_path):
    from mailmgr.core.llm import LlmResult

    report = tmp_path / "bench.jsonl"
    ranked = SearchOutcome((Candidate(row(1), "mail", "mail_body", None, None, BODY),), False)
    deps = setup(LlmResult("", 1, "fake", "fake", status="failed", cut=True), outcomes=[ranked])

    batch = semantic_search_bench.answer_all(
        [question()], lambda task: task(deps, Budget(), lambda: None), repeat=1, report=report
    )
    semantic_search_bench.judge_pending_rows(
        batch, explore_bench.BenchJudges(lambda payload, known: pytest.fail("판정 호출"))
    )
    saved = report_rows(report)[0]
    assert saved["failed"] is False
    assert saved["verdict"] == "none"
    assert saved["failure_stage"] == "grade_invalid"


def test_semantic_search_bench_resumes_and_rejudges_legacy_benchmark_tag(tmp_path):
    report = tmp_path / "old.jsonl"
    questions = [question()]
    deps = setup({"quotes": []}, {"quotes": []}, outcomes=[SearchOutcome((), False)] * 2)
    semantic_search_bench.answer_all(
        questions, lambda task: task(deps, Budget(), lambda: None), repeat=1, report=report
    )
    row = report_rows(report)[0]
    assert row["benchmark"] == "semantic_search"
    row["benchmark"] = "evidence"
    report.write_text(json.dumps(row) + "\n", encoding="utf-8")
    batch = semantic_search_bench.answer_all(
        questions, lambda _: pytest.fail("rerun"), repeat=1, report=report, resume=True
    )
    assert batch.rows["a"]["benchmark"] == "semantic_search"
    out, metrics = semantic_search_bench.rejudge_report(
        report, explore_bench.BenchJudges(lambda *_: pytest.fail("judge"))
    )
    assert metrics["questions"] == 1 and report_rows(out)[0]["benchmark"] == "semantic_search"
    assert report_rows(report)[0]["benchmark"] == "evidence"


def test_semantic_search_benchmark_counts_explore_shell_calls():
    from mailmgr.features.qa import evaluation

    got = semantic_search_bench._empty_row(evaluation.QuestionTurn("합성 질문", (), None))
    got["seconds"] = 0.0
    got["history"] = [{"explore": [{"tool": "sh"}, {"tool": "ask_image"}, {"tool": "sh"}]}]
    assert semantic_search_bench._metrics([got])["sh_calls"] == 2
