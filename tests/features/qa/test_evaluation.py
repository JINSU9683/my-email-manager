import json
import threading
from dataclasses import replace
from pathlib import Path

import pytest

from mailmgr.features.qa import evaluation
from mailmgr.features.qa import store as persistence
from mailmgr.features.qa.domain.answer import Answer, Citation
from mailmgr.features.qa.domain.ledger import Ledger
from mailmgr.features.qa.graph import RunResult
from mailmgr.features.qa.ports import TokenUsage
from mailmgr.features.qa.runner import Busy, QaRunner, tokens_of

from .conftest import add_mail
from .fakes import setup, tool


def result(text="답 [1](#cite-1)", ids=(1,), outcome="answered", research=0):
    answer = Answer(text, tuple(Citation(i + 1, "mail", mid) for i, mid in enumerate(ids)), ids, outcome, 0)
    return RunResult(answer, Ledger(), {}, 2, 4, research)


def question(qid="q", kind="body", ids=(1,), must=None):
    return evaluation.Question(qid, kind, (evaluation.QuestionTurn("합성 질문", ids, must),))


def test_answer_phase_marks_pending_and_calls_no_judge(tmp_path):
    questions = [question(str(i), must=("정답",)) for i in range(4)] + [question("none")]
    replies = iter([result("다른 표기 [1]"), result("정답 [1]"), result(""), RuntimeError("실패"), result()])

    def run(q, h):
        reply = next(replies)
        if isinstance(reply, Exception):
            raise reply
        return reply

    batch = evaluation.answer_all(questions, run, report=tmp_path / "answers.jsonl")
    scores = [row["score"] for row in batch.rows.values()]
    assert [s["judged_correct"] for s in scores] == [None, True, False, False, None]
    assert [s.get("judge_pending", False) for s in scores] == [True, False, False, False, False]
    assert len((tmp_path / "answers.jsonl").read_text(encoding="utf-8").splitlines()) == 5


def test_before_judge_runs_once_between_answer_and_judge_phases():
    events = []

    def run(q, h):
        events.append("answer")
        return result("다른 표기 [1]")

    def judge(*args):
        events.append("judge")
        return True

    got = evaluation.evaluate(
        [question("a", must=("정답",)), question("b", must=("정답",))],
        run,
        judge=judge,
        before_judge=lambda: events.append("release"),
    )
    assert events == ["answer", "answer", "release", "judge", "judge"]
    assert got["judged_accuracy"] == 1 and got["answer_accuracy"] == 0


def test_judge_phase_rewrites_report_with_judgements(tmp_path):
    report = tmp_path / "answers.jsonl"
    batch = evaluation.answer_all(
        [question(must=("정답",))], lambda q, h: result("다른 표기 [1]"), report=report
    )
    assert json.loads(report.read_text(encoding="utf-8"))["score"]["judge_pending"] is True
    judge = FakeJudge(True)
    evaluation.judge_pending_rows(batch, judge)
    row = json.loads(report.read_text(encoding="utf-8"))
    assert row["score"]["judged_correct"] is True
    assert "judge_pending" not in row["score"]
    got = evaluation.finish(batch)
    assert got["outcomes"]["q"]["judged"] is True
    assert got["details"][0]["answer_correct"] is False


def test_tool_counts_include_main_sh_and_legacy_grep():
    def run(q, h):
        return replace(
            result(),
            process={"steps": [{"tool": "sh"}, {"tool": "sh", "repeated": True}, {"tool": "grep"}]},
        )

    report = evaluation.evaluate([question()], run)
    assert report["sh_calls"] == report["details"][0]["sh_calls"] == 2
    assert report["grep_calls"] == report["by_type"]["body"]["grep_calls"] == 1
    repeated = evaluation.aggregate([report, report])
    assert repeated["sh_calls"] == 4 and repeated["grep_calls"] == 2


def test_resume_after_stop_in_judge_phase_does_not_answer_again(tmp_path):
    report = tmp_path / "answers.jsonl"
    questions = [question(qid, must=("정답",)) for qid in ("a", "b", "c")]
    batch = evaluation.answer_all(questions, lambda q, h: result("다른 표기 [1]"), report=report)
    calls = []

    def interrupted(*args):
        calls.append(1)
        if len(calls) == 2:
            raise KeyboardInterrupt
        return True

    with pytest.raises(KeyboardInterrupt):
        evaluation.judge_pending_rows(batch, interrupted)
    rows = [json.loads(line) for line in report.read_text(encoding="utf-8").splitlines()]
    assert [r["score"].get("judge_pending", False) for r in rows] == [False, True, True]
    judge = FakeJudge(False, True)
    got = evaluation.evaluate(
        questions,
        lambda *a: pytest.fail("완료한 답변을 다시 실행함"),
        report=report,
        resume=True,
        judge=judge,
    )
    assert len(judge.calls) == 2
    assert [d["judged_correct"] for d in got["details"]] == [True, False, True]


def test_old_report_without_pending_key_still_resumes(tmp_path):
    report = tmp_path / "old.jsonl"
    questions = [question(must=("정답",))]
    evaluation.evaluate(questions, lambda q, h: result(), judge=lambda *a: True, report=report)
    row = json.loads(report.read_text(encoding="utf-8"))
    assert "judge_pending" not in row["score"]
    got = evaluation.evaluate(
        questions,
        lambda *a: pytest.fail("이전 답변을 다시 실행함"),
        judge=lambda *a: pytest.fail("이전 판정을 다시 실행함"),
        report=report,
        resume=True,
    )
    assert got["judged_accuracy"] == 1


def test_aggregate_reports_mean_min_max_and_per_question_counts():
    questions = [question("Q1", must=("답",)), question("Q2", "other", must=("답",))]
    runs = []
    for correct in [(True, False), (True, True), (False, False)]:
        selected = [replace(q, turns=(replace(q.turns[0], must_contain=("정확",)),)) for q in questions]
        replies = iter(
            result("정확 [1](#cite-1)" if ok else "누락 [2](#cite-2)", ids=(1,) if ok else (2,))
            for ok in correct
        )
        runs.append(
            evaluation.evaluate(selected, lambda q, h, replies=replies: next(replies), judge=lambda *a: False)
        )
    got = evaluation.aggregate(runs)
    assert got["runs"] == 3 and got["questions"] == 2
    for key in ("judged_correct", "answer_correct", "citation_correct"):
        assert got[key] == {"mean": 1.0, "min": 0, "max": 2}
    assert got["per_question"] == {
        "Q1": {"type": "body", "judged": 2, "answer": 2, "cited": 2, "correct": 2},
        "Q2": {"type": "other", "judged": 1, "answer": 1, "cited": 1, "correct": 1},
    }
    assert got["by_type"]["body"] == {
        "count": 1,
        "judged_questions": 1,
        "judged_correct": {"mean": 2 / 3, "min": 0, "max": 1},
        "unknown_questions": 0,
        "unknown_correct": {"mean": 0.0, "min": 0, "max": 0},
        "unknown_correct_v2": {"mean": 0.0, "min": 0, "max": 0},
    }
    assert got["unknown"] == got["failed"] == {"mean": 0.0, "min": 0, "max": 0}
    assert evaluation.aggregate([])["runs"] == 0


def test_aggregate_sums_mandatory_checks_and_averages_run_metrics():
    runs = [
        dict(
            questions=1,
            judge_failed=1,
            unsourced_units=2,
            research_over_two=1,
            avg_seconds=2.0,
            input_tokens=10,
            outcomes={
                "Q": dict(type="body", judged=None, answer=False, cited=None, unknown=False, failed=True)
            },
        ),
        dict(
            questions=1,
            judge_failed=2,
            unsourced_units=3,
            research_over_two=1,
            avg_seconds=6.0,
            input_tokens=30,
            outcomes={
                "Q": dict(type="body", judged=True, answer=True, cited=True, unknown=True, failed=False)
            },
        ),
    ]
    got = evaluation.aggregate(runs)
    assert got["judge_failed"] == 3
    assert got["unsourced_units"] == 5
    assert "research_over_two" not in got
    assert got["avg_seconds"] == 4.0 and got["input_tokens_per_question"] == 20.0
    for key in ("judged_correct", "answer_correct", "citation_correct", "unknown", "failed"):
        assert got[key] == {"mean": 0.5, "min": 0, "max": 1}


def test_multiple_qa_files_are_merged_and_duplicate_ids_rejected(qa_store, tmp_path):
    files = [tmp_path / name for name in ("one.json", "two.json")]
    for i, path in enumerate(files):
        path.write_text(
            json.dumps([dict(id=f"Q{i}", type="unresolved", question="합성 질문")]), encoding="utf-8"
        )
    assert [q.id for q in evaluation.load_questions(qa_store.writer, files)] == ["Q0", "Q1"]
    with pytest.raises(ValueError, match="중복"):
        evaluation.load_questions(qa_store.writer, [files[0], files[0]])
    with pytest.raises(ValueError, match="중복"):
        evaluation.load_questions(qa_store.writer, files, files[0])


@pytest.mark.parametrize("kind", ["near_miss_unknown", "unanswerable"])
def test_no_answer_types_load_without_evidence(qa_store, tmp_path, kind):
    path = tmp_path / "qa.json"
    path.write_text(
        json.dumps([dict(id="Q", type=kind, question="합성 질문", evidence=[])]), encoding="utf-8"
    )
    [loaded] = evaluation.load_questions(qa_store.writer, [path])
    assert loaded.type == kind and loaded.turns[0].answer_mail_ids == ()


def test_outcomes_are_not_stored_in_eval_run(eval_db):
    summary = evaluation.evaluate([question("private-id", must=("답",))], lambda q, h: result())
    assert summary["outcomes"] == {
        "private-id": {
            "type": "body",
            "judged": True,
            "answer": True,
            "cited": True,
            "strict_cited": True,
            "unknown": False,
            "unknown_correct": None,
            "failed": False,
            "unknown_correct_v2": None,
        }
    }
    persistence.save_eval(eval_db.writer, summary)
    saved = persistence.get_eval(eval_db.writer)
    assert "outcomes" not in saved and "private-id" not in json.dumps(saved)


def test_citation_accuracy_counts_any_answer_mail():
    questions = [question(ids=(2, 3)), question("b", ids=(4,)), question("c", ids=())]
    replies = iter([result(ids=(3, 9)), result(ids=(5,)), result("", (), "unknown")])
    summary = evaluation.evaluate(questions, lambda q, h: next(replies))
    assert summary["citation_accuracy"] == 0.5
    assert summary["avg_calls"] == summary["max_calls"] == 4


def test_citation_accuracy_accepts_restored_evidence_from_stored_question(eval_db, qa_store):
    with qa_store.batch() as conn:
        add_mail(conn, 1)
        add_mail(conn, 2, restored=True)
        conn.execute(
            "INSERT INTO body_block(mail_id,seq,kind,text_md,quoted_mail_id) VALUES (1,1,'quote','합성',2)"
        )
    eval_db.writer.execute("INSERT INTO search_eval_question VALUES('a','합성 질문','[1]','body','user',1)")
    questions = evaluation.load_questions(qa_store.writer, eval_conn=eval_db.writer)
    summary = evaluation.evaluate(questions, lambda q, h: result(ids=(2,)))
    assert summary["citation_accuracy"] == 1.0
    assert summary["strict_citation_accuracy"] == 0.0


def test_unknown_rate_and_unresolved_accuracy():
    replies = iter([result("", (), "unknown"), result(), result()])
    summary = evaluation.evaluate(
        [question("a", "unresolved", ()), question("b", "unresolved", ()), question("c")],
        lambda q, h: next(replies),
    )
    assert summary["unknown_rate"] == pytest.approx(1 / 3)
    assert summary["unknown_accuracy"] == 0.5


def test_questions_without_expected_strings_are_counted_as_unscored():
    replies = iter([result(), result()])
    summary = evaluation.evaluate(
        [question("points", ids=(1,)), question("fact", ids=(1,), must=("답",))],
        lambda q, h: next(replies),
    )
    assert summary["questions"] == 2
    assert summary["unscored"] == 1


def test_unresolved_with_evidence_is_scored_like_other_types():
    summary = evaluation.evaluate(
        [question("a", "unresolved", (1,), must=("미결",))],
        lambda q, h: result("아직 미결입니다 [1](#cite-1)"),
    )
    assert summary["unknown_accuracy"] is None
    assert summary["answer_accuracy"] == 1


def test_answer_accuracy_ignores_case_and_spaces():
    summary = evaluation.evaluate(
        [question(must=("A B", "다 음"))], lambda q, h: result("ab 다\n음 [1](#cite-1)")
    )
    assert summary["answer_accuracy"] == 1
    summary = evaluation.evaluate([question(must=("ab", "누락"))], lambda q, h: result("ab [1](#cite-1)"))
    assert summary["answer_accuracy"] == 0


def test_answer_accuracy_ignores_thousands_separators_and_markdown():
    answer = "한도는 **15,000원** [1](#cite-1-0), 총액 `800,000`원 __1800000__ [2](#cite-2)."
    for must in (("15,000원",), ("15000원",), ("800000원",), ("1,800,000",), ("총액800,000원1,800,000",)):
        summary = evaluation.evaluate([question(must=must)], lambda q, h: result(answer))
        assert summary["answer_accuracy"] == 1, must
    for must in (("150,00원",), ("[1]",), ("cite",), ("2026-01-02",)):
        summary = evaluation.evaluate([question(must=must)], lambda q, h: result(answer))
        assert summary["answer_accuracy"] == 0, must


def test_mandatory_checks_count_unsourced_units_without_research_limit():
    summary = evaluation.evaluate(
        [question()], lambda q, h: result("누락 문장\n\n답 [1](#cite-1)", research=3)
    )
    assert summary["unsourced_units"] == 1
    assert "research_over_two" not in summary
    # 삭제 추적용 mail_ids에는 최종 답에 없는 메일도 들어 있으므로 채점에 쓰면 안 된다.
    reply = result(ids=(2,))
    reply = replace(reply, answer=replace(reply.answer, mail_ids=(1, 2)))
    assert evaluation.evaluate([question()], lambda q, h: reply)["citation_accuracy"] == 0


def test_followups_use_transcript(qa_store):
    from langchain_core.messages import ToolMessage

    from .fakes import BODY
    from .test_transcript import first_deps, main_messages

    add_mail(qa_store.writer, 1)
    deps = first_deps()
    deps.llm.responses.extend(
        [
            tool("submit_answer", answer="이어 답하기 [2]", not_found=[]),
            {"units": [{"n": 1, "supported": True}]},
        ]
    )
    runner = QaRunner(qa_store.data_dir, lambda _: deps, config=qa_store.config)
    try:
        q = evaluation.Question(
            "f",
            "followup",
            (evaluation.QuestionTurn("첫 질문", (1,)), evaluation.QuestionTurn("이어 질문", (1,))),
        )
        got = evaluation.evaluate([q], runner.run_once)
        assert got["citation_accuracy"] == 1
        assert any(isinstance(m, ToolMessage) and BODY in m.text for m in main_messages(deps))
    finally:
        runner.close()


def test_followup_scores_second_turn_with_first_turn_history():
    calls = []

    def run(q, history):
        calls.append((q, list(history)))
        return result("첫 답 [1](#cite-1)") if not history else result("Second [1](#cite-1)", (2,))

    q = evaluation.Question(
        "follow",
        "followup",
        (
            evaluation.QuestionTurn("첫 질문", (1,), ("틀린 기대",)),
            evaluation.QuestionTurn("그 메일은?", (2,), ("second",)),
        ),
    )
    summary = evaluation.evaluate([q], run)
    assert calls[0][1] == []
    assert calls[1][1][0]["status"] == "done"
    assert calls[1][1][0]["citations"][0]["mail_id"] == 1
    assert summary["answer_accuracy"] == summary["citation_accuracy"] == 1
    assert summary["avg_calls"] == 8


def test_sample_is_stratified_and_seeded():
    questions = [question(str(i), str(i // 10)) for i in range(40)]
    sampled = evaluation.sample_questions(questions, 8, 1)
    assert sampled == evaluation.sample_questions(questions, 8, 1)
    assert sampled != evaluation.sample_questions(questions, 8, 2)
    assert {kind: sum(q.type == kind for q in sampled) for kind in "0123"} == dict.fromkeys("0123", 2)


def test_resume_skips_reported_questions(tmp_path):
    report = tmp_path / "result.jsonl"
    calls = []
    questions = [question("a"), question("b")]
    evaluation.evaluate(questions[:1], lambda q, h: result(), report=report)
    summary = evaluation.evaluate(
        questions, lambda q, h: (calls.append(q), result())[1], report=report, resume=True
    )
    assert len(calls) == 1 and summary["questions"] == 2
    rows = [json.loads(line) for line in report.read_text(encoding="utf-8").splitlines()]
    assert [row["id"] for row in rows] == ["a", "b"]
    assert rows[0]["turns"][0]["question"] == "합성 질문"
    assert rows[0]["turns"][0]["citations"][0]["mail_id"] == 1


def test_resume_includes_failed_report_rows(tmp_path):
    report = tmp_path / "failed.jsonl"

    def fail(q, h):
        raise RuntimeError("저장하면 안 되는 예외 원문")

    evaluation.evaluate([question()], fail, report=report)
    summary = evaluation.evaluate(
        [question()], lambda q, h: pytest.fail("이미 보고된 문항"), report=report, resume=True
    )
    assert summary["questions"] == 1 and summary["failed"] == 1
    row = json.loads(report.read_text(encoding="utf-8"))
    assert row["questions"] == ["합성 질문"]
    assert "예외 원문" not in str(row)


def test_failed_row_carries_failure_code_and_trace_path(tmp_path):
    report = tmp_path / "failed.jsonl"
    keys = []

    def fail(q, h):
        keys.append(h.trace_key)
        exc = RuntimeError("저장하면 안 되는 예외 원문")
        exc.qa_failure = {"code": "model.http_5xx", "cause": "HTTP 502"}
        exc.qa_trace = "logs/qa-trace/eval/2026-12-13/q-t1-0011aabb.jsonl"
        raise exc

    evaluation.evaluate([question()], fail, report=report)
    row = json.loads(report.read_text(encoding="utf-8"))
    assert keys == ["q-t1"]
    assert row["failure"] == {"code": "model.http_5xx", "cause": "HTTP 502"}
    assert row["trace"].endswith("q-t1-0011aabb.jsonl")
    assert "예외 원문" not in str(row)


def test_without_qa_file_uses_search_eval_questions(eval_db, qa_store):
    add_mail(qa_store.writer, 1)
    eval_db.writer.execute(
        "INSERT INTO search_eval_question(id,question,answer_mail_ids,type,source)"
        " VALUES ('q','합성 질문','[1]','body','user')"
    )
    questions = evaluation.load_questions(qa_store.writer, eval_conn=eval_db.writer)
    assert questions == [question()]


def test_load_qa_file_resolves_sample_ids_and_followups(qa_store, tmp_path):
    add_mail(qa_store.writer, 1)
    qa_store.writer.execute("UPDATE mail SET internet_message_id='<synthetic@x>' WHERE id=1")
    (tmp_path / "messages.jsonl").write_text(
        json.dumps({"id": "M1", "internet_message_id": "<synthetic@x>"}) + "\n", encoding="utf-8"
    )
    turn = {"question": "합성 질문", "must_contain": ["답"], "evidence": [{"message_id": "M1"}]}
    path = tmp_path / "qa.json"
    path.write_text(json.dumps([{"id": "f", "type": "followup", "turns": [turn, turn]}]), encoding="utf-8")
    loaded = evaluation.load_qa_file(path, qa_store.writer)
    assert len(loaded[0].turns) == 2 and loaded[0].turns[0].answer_mail_ids == (1,)
    path.write_text('[{"id":"bad"}]', encoding="utf-8")
    with pytest.raises(ValueError, match="평가"):
        evaluation.load_qa_file(path, qa_store.writer)


def test_load_qa_file_scores_numeric_expected_values(qa_store, tmp_path):
    add_mail(qa_store.writer, 1)
    qa_store.writer.execute("UPDATE mail SET internet_message_id='<numeric@x>' WHERE id=1")
    path = tmp_path / "numeric.json"
    path.write_text(
        json.dumps(
            [
                dict(
                    id="numeric",
                    type="body",
                    question="합성 수치는?",
                    must_contain=["측정", 37, 4.25, 0],
                    evidence=[dict(message_id="<numeric@x>")],
                )
            ]
        ),
        encoding="utf-8",
    )
    loaded = evaluation.load_qa_file(path, qa_store.writer)
    summary = evaluation.evaluate(loaded, lambda q, h: result("측정 37 4.25 0 [1](#cite-1)"))
    assert summary["answer_accuracy"] == 1
    summary = evaluation.evaluate(loaded, lambda q, h: result("측정 37 0 [1](#cite-1)"))
    assert summary["answer_accuracy"] == 0


@pytest.mark.parametrize("value", [True, None, [], {}, "", "  "])
def test_load_qa_file_rejects_non_numeric_non_text_expected_values(qa_store, tmp_path, value):
    path = tmp_path / "invalid.json"
    path.write_text(
        json.dumps([dict(id="invalid", type="unresolved", question="합성 질문", must_contain=[value])]),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="평가"):
        evaluation.load_qa_file(path, qa_store.writer)


def test_eval_run_stores_numbers_only(eval_db, caplog):
    summary = evaluation.evaluate([question()], lambda q, h: result())
    persistence.save_eval(eval_db.writer, summary)
    saved = persistence.get_eval(eval_db.writer)
    assert saved["questions"] == 1
    assert "합성 질문" not in json.dumps(saved, ensure_ascii=False)
    assert "답" not in json.dumps(saved, ensure_ascii=False)
    assert not caplog.text


def test_failure_and_stop_do_not_leak_or_write_late_report(tmp_path):
    def fail(q, h):
        raise RuntimeError("비밀 질문 원문")

    summary = evaluation.evaluate([question()], fail)
    assert summary["failed"] == 1 and "비밀" not in str(summary)
    stopped = threading.Event()
    report = tmp_path / "report.jsonl"

    def late(q, h):
        stopped.set()
        return result()

    summary = evaluation.evaluate([question()], late, stopped=stopped.is_set, report=report)
    assert summary["questions"] == 0
    assert not report.read_text(encoding="utf-8")


def test_eval_and_turn_are_mutually_exclusive(chat_db, qa_store):
    runner = QaRunner(
        qa_store.data_dir,
        lambda _: setup(tool("submit_answer", answer="", not_found=[])),
        config=qa_store.config,
    )
    try:
        with runner.reserve_evaluation():
            assert runner.busy() and runner.running_turn_id is None
            with pytest.raises(Busy):
                runner.start(None, "질문")
            with pytest.raises(Busy):
                runner.retry(1)
            errors = []

            def other_thread():
                try:
                    runner.run_once("질문", [])
                except Busy:
                    errors.append(True)

            thread = threading.Thread(target=other_thread)
            thread.start()
            thread.join(2)
            assert errors == [True]
            assert runner.run_once("평가", []).answer.outcome == "unknown"
            assert runner.busy()  # 문항 사이에도 예약 유지
        assert not runner.busy()
        assert chat_db.writer.execute("SELECT count(*) FROM qa_turn").fetchone()[0] == 0
    finally:
        runner.close()


def test_running_turn_rejects_eval_reservation(qa_store):
    entered, release = threading.Event(), threading.Event()
    deps = setup(
        tool("submit_answer", answer="", not_found=[]),
        after_call=lambda: (entered.set(), release.wait(5)),
    )
    runner = QaRunner(qa_store.data_dir, lambda _: deps, config=qa_store.config)
    try:
        runner.start(None, "합성 질문")
        assert entered.wait(2)
        with pytest.raises(Busy), runner.reserve_evaluation():
            pytest.fail("실행 중에 평가 예약 허용")
    finally:
        release.set()
        runner.close()


def test_evaluation_reservation_stop_and_exception_release(qa_store):
    runner = QaRunner(qa_store.data_dir, lambda _: setup(), config=qa_store.config)
    try:
        with pytest.raises(InterruptedError), runner.reserve_evaluation():
            runner.stop_evaluation()
            runner.run_once("평가", [])
        assert not runner.busy()
        with runner.reserve_evaluation():
            assert runner.busy()
        assert not runner.busy()
    finally:
        runner.close()


def test_followups_file_well_formed():
    folder = Path(__file__).resolve().parents[3] / "pst_sample" / "2026-11-08_v1.0.0"
    path = folder / "qa_followups_v1.json"
    if not path.exists():
        pytest.skip("로컬 합성 샘플 없음")
    messages = {
        json.loads(line)["id"]
        for line in (folder / "messages.jsonl").read_text(encoding="utf-8").splitlines()
    }
    questions = json.loads(path.read_text(encoding="utf-8"))
    assert len(questions) == 10
    assert len({q["id"] for q in questions}) == 10
    for q in questions:
        assert q["type"] == "followup" and len(q["turns"]) == 2
        for turn in q["turns"]:
            assert turn["question"] and turn["must_contain"] and turn["evidence"]
            assert {e["message_id"] for e in turn["evidence"]} <= messages


def test_timeout_of_one_question_does_not_stop_next_question(qa_store, monkeypatch):
    runner = QaRunner(
        qa_store.data_dir,
        lambda _: setup(tool("submit_answer", answer="", not_found=[])),
        config=qa_store.config,
    )
    executions = []
    original = runner._execute

    def remember(execution, *args, **kwargs):
        executions.append(execution)
        return original(execution, *args, **kwargs)

    monkeypatch.setattr(runner, "_execute", remember)
    try:
        with runner.reserve_evaluation():
            assert runner.run_once("첫 문항", []).answer.outcome == "unknown"
            runner._timeout(executions[0])  # 첫 문항의 마무리 여유가 지난 상황
            assert runner.run_once("둘째 문항", []).answer.outcome == "unknown"
            assert runner.busy()
        assert not runner.busy()
    finally:
        runner.close()


def test_runner_time_limit_is_reported_as_timeout_with_failure_and_trace(qa_store, monkeypatch):
    """마무리 여유까지 지나 러너가 멈춘 평가 문항은 internal이 아니라 시간 한도로 남는다(2026-12-14)."""
    from mailmgr.features.qa import runner as runner_module

    monkeypatch.setenv("MAILMGR_QA_TRACE", "failed")
    runner = QaRunner(
        qa_store.data_dir,
        lambda _: setup(tool("submit_answer", answer="", not_found=[])),
        config=qa_store.config,
    )
    executions = []
    original_execute, original_run = runner._execute, runner_module.run

    def remember(execution, *args, **kwargs):
        executions.append(execution)
        return original_execute(execution, *args, **kwargs)

    def run_past_limit(question_text, history, **kwargs):
        runner._timeout(executions[-1])  # 강제 종료 타이머가 울린 상황
        kwargs["check_cancel"]()  # 그래프가 다음 확인 지점에서 멈춘다
        return original_run(question_text, history, **kwargs)

    monkeypatch.setattr(runner, "_execute", remember)
    monkeypatch.setattr(runner_module, "run", run_past_limit)
    try:
        with runner.reserve_evaluation():
            row = evaluation.answer_question(question("late"), runner.run_once, lambda: False)
    finally:
        runner.close()
    assert row is not None and row["error"] == "timeout"
    assert row["failure"]["code"] == "turn.time_limit"
    assert row["failure"]["exception"] == "TimeoutError" and row["failure"]["at"] not in ("", "-")
    assert Path(row["trace"]).exists()


def test_failure_outside_runner_keeps_exception_kind_and_location():
    """러너 밖(평가 후처리 등)에서 난 예외도 종류·위치를 실패 줄에 남긴다. 메시지는 남기지 않는다."""

    def broken(q, h):
        raise KeyError("비밀 메일 글")

    row = evaluation.answer_question(question("broken"), broken, lambda: False)
    assert row is not None and row["error"] == "internal"
    failure = row["failure"]
    assert failure["code"] == "internal.exception" and failure["exception"] == "KeyError"
    assert "broken" in failure["at"]
    assert "비밀" not in json.dumps(row, ensure_ascii=False)


class FakeJudge:
    def __init__(self, *verdicts):
        self.verdicts = list(verdicts)
        self.calls = []

    def __call__(self, question, expected, answer):
        self.calls.append((question, tuple(expected), answer))
        verdict = self.verdicts.pop(0)
        if isinstance(verdict, Exception):
            raise verdict
        return verdict


def test_judged_accuracy_uses_judge_only_when_string_match_fails():
    judge = FakeJudge(True, False)
    questions = [question("a", must=("3 dB",)), question("b", must=("2.2Ω",)), question("c", must=("4%",))]
    replies = iter(
        [result("감쇠는 3 dB [1](#cite-1)"), result("저항은 2.2 ohm [1](#cite-1)"), result("5% [1]")]
    )
    summary = evaluation.evaluate(questions, lambda q, h: next(replies), judge=judge)
    # 문자열 일치로 맞은 첫 문항은 부르지 않고, 출처 링크를 뺀 답변을 넘긴다.
    assert judge.calls == [("합성 질문", ("2.2Ω",), "저항은 2.2 ohm"), ("합성 질문", ("4%",), "5%")]
    assert [d["judged_correct"] for d in summary["details"]] == [True, True, False]
    assert summary["judged_accuracy"] == pytest.approx(2 / 3)
    assert summary["answer_accuracy"] == pytest.approx(1 / 3)
    assert summary["judge_failed"] == 0
    assert summary["by_type"]["body"]["judged_accuracy"] == pytest.approx(2 / 3)


def test_judge_not_called_for_empty_or_failed_answer():
    judge = FakeJudge()

    def run(q, h):
        if q == "실패":
            raise RuntimeError("실패")
        return result("", (), "unknown")

    questions = [
        question("empty", must=("값",)),
        evaluation.Question("fail", "body", (evaluation.QuestionTurn("실패", (1,), ("값",)),)),
        question("none", "unresolved", ()),
    ]
    summary = evaluation.evaluate(questions, run, judge=judge)
    assert judge.calls == []
    assert [d["judged_correct"] for d in summary["details"]] == [False, False, None]
    assert summary["judged_accuracy"] == 0 and summary["judge_failed"] == 0


def test_judge_failure_excluded_from_denominator_and_counted():
    # 처음과 다시 시도 두 번이 모두 실패해야 채점 실패다.
    judge = FakeJudge(*(RuntimeError("비밀 판정 오류") for _ in range(3)), True)
    questions = [question("a", must=("x",)), question("b", must=("y",))]
    summary = evaluation.evaluate(questions, lambda q, h: result("다른 표기 [1](#cite-1)"), judge=judge)
    assert [d["judged_correct"] for d in summary["details"]] == [None, True]
    assert summary["judged_accuracy"] == 1 and summary["judge_failed"] == 1
    assert summary["by_type"]["body"]["judge_failed"] == 1
    assert "비밀" not in str(summary)


def test_judge_inconsistent_items_means_incorrect():
    expected = ("3 dB", "2026-05-06")
    both = [{"expected": "3 dB", "present": True}, {"expected": "2026-05-06", "present": True}]
    assert evaluation.parse_judgement(json.dumps({"items": both, "correct": True}), expected) is True
    assert evaluation.parse_judgement(json.dumps({"items": both, "correct": False}), expected) is False
    one_false = [both[0], {"expected": "2026-05-06", "present": False}]
    assert evaluation.parse_judgement(json.dumps({"items": one_false, "correct": True}), expected) is False
    assert evaluation.parse_judgement(json.dumps({"items": both[:1], "correct": True}), expected) is False
    # 표기만 다른 항목 이름은 같은 항목으로 본다.
    spaced = [{"expected": "3dB", "present": True}, both[1]]
    assert evaluation.parse_judgement(json.dumps({"items": spaced, "correct": True}), expected) is True
    for bad in (
        "아님",
        "[]",
        '{"items":[],"correct":"yes"}',
        '{"correct":true}',
        '{"items":[1],"correct":true}',
    ):
        with pytest.raises(ValueError):
            evaluation.parse_judgement(bad, expected)


def test_judge_input_removes_citations_and_keeps_data_separate():
    payload = json.loads(evaluation.judge_input("질문", ["값"], "답 [1](#cite-1-0) 그리고 [2, 3]."))
    assert payload == {"question": "질문", "expected": ["값"], "answer": "답  그리고 ."}


def test_without_judge_judged_is_none():
    questions = [question("a", must=("x",)), question("b", must=("다른",)), question("c", must=("값",))]
    replies = iter([result("x [1](#cite-1)"), result("표기 차이 [1](#cite-1)"), result("", (), "unknown")])
    summary = evaluation.evaluate(questions, lambda q, h: next(replies))
    assert [d["judged_correct"] for d in summary["details"]] == [True, None, False]
    assert summary["judged_accuracy"] == 0.5 and summary["judge_failed"] == 0


def test_resume_with_old_report_rows_without_judged_field(tmp_path):
    report = tmp_path / "old.jsonl"
    evaluation.evaluate([question("a", must=("다른",))], lambda q, h: result(), report=report)
    rows = [json.loads(line) for line in report.read_text(encoding="utf-8").splitlines()]
    for row in rows:
        row["score"].pop("judged_correct")
        row["score"].pop("judge_failed")
    report.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
    judge = FakeJudge(True)
    summary = evaluation.evaluate(
        [question("a", must=("다른",)), question("b", must=("다른",))],
        lambda q, h: result("표기 [1](#cite-1)"),
        report=report,
        resume=True,
        judge=judge,
    )
    assert len(judge.calls) == 1  # 이전 줄은 다시 판정하지 않는다
    assert [d["judged_correct"] for d in summary["details"]] == [None, True]
    assert summary["judged_accuracy"] == 1 and summary["judge_failed"] == 0
    last = json.loads(report.read_text(encoding="utf-8").splitlines()[-1])
    assert last["score"]["judged_correct"] is True


def test_followup_judges_second_turn():
    judge = FakeJudge(True)

    def run(q, history):
        return result("첫 답 [1](#cite-1)") if not history else result("Second 표기 [1](#cite-1)", (2,))

    q = evaluation.Question(
        "follow",
        "followup",
        (
            evaluation.QuestionTurn("첫 질문", (1,), ("틀린 기대",)),
            evaluation.QuestionTurn("그 메일은?", (2,), ("둘째 값",)),
        ),
    )
    summary = evaluation.evaluate([q], run, judge=judge)
    assert judge.calls == [("그 메일은?", ("둘째 값",), "Second 표기")]
    assert summary["judged_accuracy"] == 1 and summary["answer_accuracy"] == 0


def test_eval_run_stores_judged_accuracy_and_failures(eval_db):
    columns = {r[1] for r in eval_db.writer.execute("PRAGMA table_info(qa_eval_run)")}
    assert {"judged_accuracy", "judge_failed"} <= columns
    judge = FakeJudge(RuntimeError("실패"), True)
    summary = evaluation.evaluate(
        [question("a", must=("x",)), question("b", must=("y",))],
        lambda q, h: result("다름 [1](#cite-1)"),
        judge=judge,
    )
    persistence.save_eval(eval_db.writer, summary)
    saved = persistence.get_eval(eval_db.writer)
    assert saved["judged_accuracy"] == 1 and saved["judge_failed"] == 1
    assert "합성 질문" not in json.dumps(saved, ensure_ascii=False)
    assert evaluation.summarize(saved["details"])["judge_failed"] == 1
    # 판정 정확 이전에 저장된 details도 다시 집계할 수 있다.
    old = [
        {k: v for k, v in d.items() if k not in {"judged_correct", "judge_failed"}} for d in saved["details"]
    ]
    assert evaluation.summarize(old)["judged_accuracy"] is None


def test_tokens_summed_per_turn_including_failed_question(eval_db, tmp_path):
    def run_once(text, history):
        if text == "실패":
            exc = TimeoutError("timeout")
            exc.qa_tokens = TokenUsage(7, 0, 1)  # 러너가 실패한 실행에 붙이는 그때까지의 누적
            raise exc
        return replace(result(), tokens=TokenUsage(100, 60, 9))

    followup = evaluation.Question(
        "f",
        "followup",
        (evaluation.QuestionTurn("첫 턴", (1,)), evaluation.QuestionTurn("둘째 턴", (1,))),
    )
    failing = evaluation.Question("x", "body", (evaluation.QuestionTurn("실패", (1,)),))
    report = tmp_path / "report.jsonl"
    summary = evaluation.evaluate([followup, failing], run_once, report=report)
    assert (summary["input_tokens"], summary["cached_input_tokens"], summary["output_tokens"]) == (
        207,
        120,
        19,
    )
    rows = [json.loads(line) for line in report.read_text(encoding="utf-8").splitlines()]
    assert [t["tokens"] for t in rows[0]["turns"]] == [{"input": 100, "cached_input": 60, "output": 9}] * 2
    assert rows[1]["score"]["input_tokens"] == 7
    persistence.save_eval(eval_db.writer, summary)
    saved = persistence.get_eval(eval_db.writer)
    assert evaluation.summarize(saved["details"])["output_tokens"] == 19
    # 토큰 기록 이전에 저장된 details는 0으로 집계한다.
    old = [{k: v for k, v in d.items() if not k.endswith("_tokens")} for d in saved["details"]]
    assert evaluation.summarize(old)["input_tokens"] == 0


def test_run_once_attaches_tokens_to_failure(qa_store):
    runner = QaRunner(
        qa_store.data_dir,
        lambda _: setup(RuntimeError("실패"), per_call=TokenUsage(30, 10, 0)),
        config=qa_store.config,
    )
    try:
        with pytest.raises(RuntimeError) as caught:
            runner.run_once("질문", [])
        assert tokens_of(caught.value) == TokenUsage(30, 10, 0)
    finally:
        runner.close()


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def test_lane_speed_blocks_slow_endpoint_only_near_the_end():
    clock = _Clock()
    speed = evaluation.LaneSpeed(clock)
    for endpoint in ("a", "b", "c", "d"):
        speed.start(endpoint)
    clock.now = 60
    speed.record("a", 30)
    speed.record("b", 28)
    speed.record("c", 3)
    # d는 아직 끝낸 문항이 없어 판단하지 않는다.
    assert speed.slow("c", 79, 100) is None
    assert speed.slow("c", 80, 100) == (3.0, 28.0)
    assert speed.slow("a", 80, 100) is None
    assert speed.slow("d", 90, 100) is None


def test_lane_speed_needs_two_measured_endpoints():
    clock = _Clock()
    speed = evaluation.LaneSpeed(clock)
    speed.start("a")
    speed.start("b")
    clock.now = 60
    speed.record("a", 1)
    assert speed.slow("a", 9, 10) is None


def test_lane_speed_boundary_is_half_of_median():
    clock = _Clock()
    speed = evaluation.LaneSpeed(clock)
    for endpoint in ("a", "b", "c"):
        speed.start(endpoint)
    clock.now = 60
    speed.record("a", 20)
    speed.record("b", 20)
    speed.record("c", 10)
    assert speed.slow("c", 8, 10) == (10.0, 20.0)
    speed.record("c", 1)
    assert speed.slow("c", 8, 10) is None


def test_row_calls_reads_bench_and_eval_rows():
    assert evaluation.row_calls({"llm_calls": 7}) == 7
    assert evaluation.row_calls({"turns": [{"llm_calls": 3}, {"llm_calls": 2}]}) == 5
    assert evaluation.row_calls({}) == 0


def test_slow_lane_stops_taking_questions_and_others_finish(monkeypatch, capsys):
    import time

    class Blocking(evaluation.LaneSpeed):
        def slow(self, endpoint, done, total):
            return (1.0, 10.0) if endpoint == "slow" and done >= 0.8 * total else None

    monkeypatch.setattr(evaluation, "LaneSpeed", Blocking)
    questions = [question(f"q{i}") for i in range(20)]

    def answer(q, _stopping):
        time.sleep(0.005)
        return {"id": q.id, "llm_calls": 1}

    lanes = evaluation.AnswerLanes(("fast", "slow", "fast2"), "fast", frozenset())
    batch = evaluation.collect_answers(
        questions,
        answer,
        lambda _q, _row: False,
        settings={},
        report=None,
        resume=False,
        lanes=lanes,
        cancel_running=lambda: None,
    )
    assert sorted(batch.rows) == sorted(q.id for q in questions)
    # 막힌 뒤 느린 칸은 새 문항을 받지 않으므로, 끝난 순서로 마지막 20% 안에 느린 칸이 시작한 문항은 없다
    # (막히기 전에 가져간 문항 하나는 그 뒤에 끝날 수 있어 하나까지 허용한다).
    order = list(batch.rows.values())
    assert sum(1 for row in order[17:] if row.get("endpoint") == "slow") <= 1
    assert capsys.readouterr().err.count("느린 연결 slow") <= 1


def test_resume_and_rejudge_read_legacy_research_score_and_explore_trace(tmp_path):
    report = tmp_path / "legacy.jsonl"
    questions = [question()]
    process = {"steps": [{"tool": "explore", "reader": {"model_calls": 3}}]}
    run = replace(result(), process=process)
    evaluation.answer_all(questions, lambda *a: run, report=report)
    row = json.loads(report.read_bytes())
    row["score"]["research_over_two"] = 1
    report.write_text(json.dumps(row) + "\n", encoding="utf-8")
    original = report.read_bytes()

    batch = evaluation.answer_all(questions, lambda *a: pytest.fail("rerun"), report=report, resume=True)
    expected = [{"tool": "explore", "explore": {"model_calls": 3}}]
    assert batch.rows["q"]["turns"][0]["process"]["steps"] == expected
    out, stats = evaluation.rejudge_report(report, None)
    assert stats["questions"] == evaluation.finish(batch)["questions"] == 1
    assert "research_over_two" not in stats
    assert json.loads(out.read_bytes())["turns"][0]["process"]["steps"] == expected
    assert report.read_bytes() == original
