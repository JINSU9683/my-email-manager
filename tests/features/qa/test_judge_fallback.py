"""채점 대체 규칙·동시 채점·다시 채점. 채점은 모두 가짜다."""

import json
import threading
import time

import pytest

from mailmgr.features.qa import evaluation
from mailmgr.features.qa import store as persistence
from mailmgr.features.qa.domain.answer import Answer, Citation
from mailmgr.features.qa.domain.ledger import Ledger
from mailmgr.features.qa.graph import RunResult


def result(text="다른 표기 [1](#cite-1)"):
    return RunResult(Answer(text, (Citation(1, "mail", 1),), (1,), "answered", 0), Ledger(), {}, 2, 4, 0)


def question(qid, must=("정답",)):
    return evaluation.Question(qid, "body", (evaluation.QuestionTurn(f"질문 {qid}", (1,), must),))


class Judge:
    """질문별로 판정·예외를 정하는 가짜 채점. 스레드에서 불러도 된다."""

    def __init__(self, verdicts=None, default=True):
        self.verdicts = verdicts or {}
        self.default = default
        self.calls = []
        self.lock = threading.Lock()

    def __call__(self, question, expected, answer):
        with self.lock:
            self.calls.append(question)
        verdict = self.verdicts.get(question, self.default)
        if isinstance(verdict, Exception):
            raise verdict
        return verdict


def answered(questions, tmp_path=None):
    report = tmp_path / "answers.jsonl" if tmp_path else None
    return evaluation.answer_all(questions, lambda q, h: result(), report=report)


def test_primary_failure_falls_back_for_that_question_only(tmp_path):
    questions = [question(q) for q in "abc"]
    batch = answered(questions, tmp_path)
    primary = Judge({"질문 b": RuntimeError("limit")})
    backup = Judge(default=False)
    evaluation.judge_pending_rows(batch, evaluation.Judges(primary, backup, "external"), concurrency=1)
    assert primary.calls == ["질문 a", "질문 b", "질문 c"]
    assert backup.calls == ["질문 b"]
    scores = {qid: row["score"] for qid, row in batch.rows.items()}
    assert [scores[q]["judge_by"] for q in "abc"] == ["external", "backup", "external"]
    assert [scores[q]["judged_correct"] for q in "abc"] == [True, False, True]
    rows = [
        json.loads(line) for line in (tmp_path / "answers.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert [r["score"]["judge_by"] for r in rows] == ["external", "backup", "external"]
    got = evaluation.finish(batch)
    assert got["judge_backup"] == 1 and got["judge_failed"] == 0
    assert got["settings"]["judge"] == "external"


def test_two_consecutive_primary_failures_switch_rest_to_backup():
    questions = [question(q) for q in "abcde"]
    batch = answered(questions)
    primary = Judge({"질문 b": RuntimeError("limit"), "질문 c": RuntimeError("limit")})
    backup = Judge()
    evaluation.judge_pending_rows(batch, evaluation.Judges(primary, backup, "external"), concurrency=1)
    assert primary.calls == ["질문 a", "질문 b", "질문 c"]
    assert backup.calls == ["질문 b", "질문 c", "질문 d", "질문 e"]
    assert [batch.rows[q]["score"]["judge_by"] for q in "abcde"] == [
        "external",
        "backup",
        "backup",
        "backup",
        "backup",
    ]
    assert evaluation.finish(batch)["judge_backup"] == 4


def test_primary_success_resets_consecutive_failures():
    batch = answered([question(q) for q in "abcd"])
    primary = Judge({"질문 a": RuntimeError("x"), "질문 c": RuntimeError("x")})
    backup = Judge()
    evaluation.judge_pending_rows(batch, evaluation.Judges(primary, backup, "external"), concurrency=1)
    assert primary.calls == ["질문 a", "질문 b", "질문 c", "질문 d"]
    assert backup.calls == ["질문 a", "질문 c"]


def test_both_judges_failing_leaves_no_verdict():
    batch = answered([question("a"), question("b")])
    primary = Judge({"질문 a": RuntimeError("x")})
    # 판정 없음(None)도 실패로 본다.
    backup = Judge({"질문 a": None})
    evaluation.judge_pending_rows(batch, evaluation.Judges(primary, backup, "external"), concurrency=1)
    score = batch.rows["a"]["score"]
    assert score["judged_correct"] is None and score["judge_failed"] is True
    assert "judge_by" not in score
    got = evaluation.finish(batch)
    assert got["judge_failed"] == 1 and got["judge_backup"] == 0 and got["judged_accuracy"] == 1


def test_plain_judge_without_backup_keeps_calling_it():
    batch = answered([question(q) for q in "abcd"])
    judge = Judge(default=RuntimeError("x"))
    evaluation.judge_pending_rows(batch, judge, concurrency=1)
    # 문항마다 처음 + 다시 시도 두 번.
    assert judge.calls == [f"질문 {q}" for q in "abcd" for _ in range(3)]
    assert all(row["score"]["judge_failed"] for row in batch.rows.values())


def slow_judge(peaks):
    lock = threading.Lock()
    state = dict(running=0)

    def judge(question, expected, answer):
        with lock:
            state["running"] += 1
            peaks.append(state["running"])
        time.sleep(0.05)
        with lock:
            state["running"] -= 1
        return True

    return judge


@pytest.mark.parametrize("judge", ["plain", "local"])
def test_local_judging_is_sequential_and_marked_local(judge):
    """평소 채점(로컬)은 지금처럼 차례로 채점한다. 대체 규칙이 없다."""
    batch = answered([question(str(i)) for i in range(6)])
    peaks = []
    slow = slow_judge(peaks)
    evaluation.judge_pending_rows(batch, slow if judge == "plain" else evaluation.Judges(slow))
    assert max(peaks) == 1
    assert {row["score"]["judge_by"] for row in batch.rows.values()} == {"local"}
    assert evaluation.finish(batch)["settings"]["judge"] == "local"


def test_judging_runs_at_most_four_at_once():
    batch = answered([question(str(i)) for i in range(12)])
    lock = threading.Lock()
    running = peak = 0

    def slow(question, expected, answer):
        nonlocal running, peak
        with lock:
            running += 1
            peak = max(peak, running)
        time.sleep(0.05)
        with lock:
            running -= 1
        return True

    evaluation.judge_pending_rows(batch, evaluation.Judges(slow, mode="external"))
    assert evaluation.JUDGE_CONCURRENCY == 4
    assert 1 < peak <= 4
    assert all(row["score"]["judged_correct"] is True for row in batch.rows.values())


def test_finished_details_store_only_numbers(tmp_path):
    from mailmgr.app.assembly import open_store

    batch = answered([question("a"), question("b")])
    evaluation.judge_pending_rows(
        batch, evaluation.Judges(Judge({"질문 a": RuntimeError("x")}), Judge(), "external"), concurrency=1
    )
    got = evaluation.finish(batch)
    assert all("judge_by" not in d for d in got["details"])
    assert [d["judge_backup"] for d in got["details"]] == [True, False]
    store = open_store(tmp_path / "data", tmp_path / "config")
    try:
        with store.batch() as conn:
            persistence.save_eval(conn, got)
        saved = persistence.get_eval(store.reader())
        assert evaluation.summarize(saved["details"])["judge_backup"] == 1
    finally:
        store.close()


def test_aggregate_sums_backup_judging():
    runs = []
    for primary_fails in ("a", "ab"):
        batch = answered([question("a"), question("b")])
        primary = Judge({f"질문 {q}": RuntimeError("x") for q in primary_fails})
        evaluation.judge_pending_rows(batch, evaluation.Judges(primary, Judge(), "external"), concurrency=1)
        runs.append(evaluation.finish(batch))
    assert evaluation.aggregate(runs)["judge_backup"] == 3


def test_judgement_accepts_code_fenced_json():
    text = '```json\n{"items":[{"expected":"3 dB","present":true}],"correct":true}\n```'
    assert evaluation.parse_judgement(text, ["3 dB"]) is True


def write_report(path, rows):
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")


def report_row(qid, answer, *, answer_correct=False, judged=False, failed=False, must=("정답",), by=None):
    score = dict(
        citation_correct=True,
        unknown=False,
        answer_correct=None if must is None else answer_correct,
        judged_correct=None if must is None else judged,
        judge_failed=False,
        unknown_correct=None,
        seconds=1.0,
        calls=2,
        unsourced_units=0,
        research_over_two=0,
        failed=failed,
        input_tokens=10,
        cached_input_tokens=0,
        output_tokens=2,
    )
    if by:
        score["judge_by"] = by
    row = dict(
        id=qid,
        type="body",
        turns=[] if failed else [dict(question=f"질문 {qid}", answer_md=answer)],
        score=score,
        questions=[f"질문 {qid}"],
    )
    if must is not None:
        row["must_contain"] = list(must)
    return row


def test_rejudge_calls_only_model_judged_lines_and_keeps_original(tmp_path):
    report = tmp_path / "base.jsonl"
    rows = [
        report_row("target", "다른 표기 [1](#cite-1)", judged=False, by="local"),
        report_row("matched", "정답 [1](#cite-1)", answer_correct=True, judged=True),
        report_row("empty", "[1](#cite-1)", judged=False),
        report_row("failed", "", failed=True),
        report_row("nomust", "아무 답", must=None),
        report_row("pending", "다른 표기"),
        # 실행 실패 줄은 turns가 빈 목록이다. failed 표시가 없어도 대상에서 빼고 판정을 그대로 둔다.
        report_row("noturns", "", judged=False),
    ]
    rows[-2]["score"].update(judged_correct=None, judge_pending=True)
    rows[-1]["turns"] = []
    write_report(report, rows)
    original = report.read_bytes()
    judge = Judge()
    out, got = evaluation.rejudge_report(report, evaluation.Judges(judge, Judge(), "external"))
    assert sorted(judge.calls) == ["질문 pending", "질문 target"]
    assert judge.calls and all("[1]" not in c for c in judge.calls)
    assert report.read_bytes() == original
    assert out == tmp_path / "base.rejudged-external.jsonl"
    new = {r["id"]: r for r in map(json.loads, out.read_text(encoding="utf-8").splitlines())}
    assert list(new) == [r["id"] for r in rows]
    assert new["target"]["score"]["judged_correct"] is True
    assert new["target"]["score"]["judge_by"] == "external"
    assert "judge_pending" not in new["pending"]["score"]
    assert new["matched"]["score"] == rows[1]["score"]
    assert new["failed"]["score"] == rows[3]["score"]
    assert new["noturns"]["score"] == rows[-1]["score"] and new["noturns"]["turns"] == []
    assert got["questions"] == 7 and got["judged_accuracy"] == pytest.approx(3 / 6)
    assert got["settings"]["judge"] == "external"


def test_rejudge_reads_missing_expected_strings_from_question_file(tmp_path):
    report = tmp_path / "old.jsonl"
    row = report_row("q1", "다른 표기")
    del row["must_contain"]
    write_report(report, [row])
    seen = []

    def judge(question, expected, answer):
        seen.append(tuple(expected))
        return False

    out, got = evaluation.rejudge_report(report, evaluation.Judges(judge), [question("q1", must=("3 dB",))])
    assert seen == [("3 dB",)] and out.name == "old.rejudged-local.jsonl"
    assert json.loads(out.read_text(encoding="utf-8"))["score"]["judged_correct"] is False
    assert got["judged_accuracy"] == 0


def test_rejudge_rejects_broken_report(tmp_path):
    report = tmp_path / "broken.jsonl"
    report.write_text("{깨짐\n", encoding="utf-8")
    with pytest.raises(ValueError):
        evaluation.rejudge_report(report, evaluation.Judges(Judge()))


def test_new_report_lines_keep_expected_strings(tmp_path):
    report = tmp_path / "answers.jsonl"
    evaluation.answer_all([question("a", must=("3 dB",))], lambda q, h: result(), report=report)
    assert json.loads(report.read_text(encoding="utf-8"))["must_contain"] == ["3 dB"]


class Flaky:
    """처음 몇 번은 실패하고 그다음 판정을 내는 가짜 채점."""

    def __init__(self, failures, verdict=True):
        self.failures, self.verdict, self.calls = failures, verdict, 0

    def __call__(self, question, expected, answer):
        self.calls += 1
        if self.calls <= self.failures:
            raise RuntimeError("gpu_busy")
        return self.verdict


def test_local_judge_retries_after_failure_and_uses_later_verdict(no_judge_retry_wait):
    batch = answered([question("a")])
    judge = Flaky(failures=2)
    evaluation.judge_pending_rows(batch, evaluation.Judges(judge), concurrency=1)
    score = batch.rows["a"]["score"]
    assert judge.calls == 3 and no_judge_retry_wait == [10.0, 30.0]
    assert score["judged_correct"] is True and score["judge_failed"] is False


def test_local_judge_fails_after_retries_are_exhausted(no_judge_retry_wait):
    batch = answered([question("a")])
    judge = Flaky(failures=5)
    evaluation.judge_pending_rows(batch, evaluation.Judges(judge), concurrency=1)
    assert judge.calls == 3 and no_judge_retry_wait == [10.0, 30.0]
    assert batch.rows["a"]["score"]["judge_failed"] is True


def test_external_backup_is_retried_but_primary_falls_back_at_once(no_judge_retry_wait):
    batch = answered([question("a")])
    primary = Judge({"질문 a": RuntimeError("limit")})
    backup = Flaky(failures=1)
    evaluation.judge_pending_rows(batch, evaluation.Judges(primary, backup, "external"), concurrency=1)
    assert primary.calls == ["질문 a"] and backup.calls == 2 and no_judge_retry_wait == [10.0]
    assert batch.rows["a"]["score"]["judge_by"] == "backup"


def test_judge_retry_stops_waiting_when_stop_requested(monkeypatch):
    batch = answered([question("a")])
    judge = Flaky(failures=5)
    stop = {"now": False}

    def wait(seconds, stopped):
        stop["now"] = True  # 기다리는 동안 중지 요청이 들어옴

    monkeypatch.setattr(evaluation, "_retry_wait", wait)
    evaluation.judge_pending_rows(batch, evaluation.Judges(judge), lambda: stop["now"], concurrency=1)
    assert judge.calls == 1
