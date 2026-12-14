"""모름 정답 문항의 새 채점 규칙(2026-12-14): partial도 확인 못 한 값을 밝히고 단정하지 않으면 맞음."""

import json

import pytest

from mailmgr.features.qa import evaluation, tracking
from mailmgr.features.qa.domain.answer import Answer, Citation
from mailmgr.features.qa.domain.ledger import Ledger
from mailmgr.features.qa.graph import RunResult


def reply(outcome: str, not_found: tuple[str, ...] = ("평가차 차대번호",)) -> RunResult:
    answer = Answer(
        "둘레에서 확인한 사실 [1](#cite-1)", (Citation(1, "mail", 1),), (1,), outcome, 0, not_found=not_found
    )
    return RunResult(answer, Ledger(), {}, 2, 4, 0)


def unknown_question(qid: str) -> evaluation.Question:
    return evaluation.Question(qid, "unresolved", (evaluation.QuestionTurn("합성 질문", (), None),))


class FakeUnknownJudge:
    """partial 답 하나마다 (밝힘, 단정) 순서로 따로 불린다. 답은 문항 순서대로 준다."""

    def __init__(self, *verdicts: tuple[object, object]) -> None:
        self.verdicts = [v for pair in verdicts for v in pair]
        self.calls: list[evaluation.UnknownRequest] = []

    def __call__(self, request: evaluation.UnknownRequest) -> bool:
        self.calls.append(request)
        verdict = self.verdicts.pop(0)
        if isinstance(verdict, Exception):
            raise verdict
        assert isinstance(verdict, bool)
        return verdict


def judges(unknown: FakeUnknownJudge) -> evaluation.Judges:
    def fact(question: str, expected: object, answer: str) -> bool:
        raise AssertionError("모름 문항은 사실 판정을 부르지 않는다")

    return evaluation.Judges(fact, unknown_primary=unknown)


def run(outcomes: list[RunResult], judge: FakeUnknownJudge) -> dict[str, object]:
    replies = iter(outcomes)
    questions = [unknown_question(str(i)) for i in range(len(outcomes))]
    return evaluation.evaluate(questions, lambda q, h: next(replies), judge=judges(judge))


def test_four_cases_old_and_new_rule_side_by_side() -> None:
    judge = FakeUnknownJudge((True, False), (True, True))
    summary = run([reply("unknown"), reply("partial"), reply("partial"), reply("answered")], judge)
    details = summary["details"]
    assert isinstance(details, list)
    # 옛 규칙(unknown만 맞음)은 그대로 남는다.
    assert [d["unknown_correct"] for d in details] == [True, False, False, False]
    assert [d["unknown_correct_v2"] for d in details] == [True, True, False, False]
    assert [d.get("unknown_named") for d in details] == [None, True, True, None]
    assert [d.get("unknown_asserted") for d in details] == [None, False, True, None]
    # partial만 부르고, 두 조건을 서로의 자료 없이 따로 묻는다(밝힘은 not_found만, 단정은 답 글만).
    assert [(c.check, c.question, c.not_found, c.answer) for c in judge.calls] == [
        ("named", "합성 질문", ("평가차 차대번호",), ""),
        ("asserted", "합성 질문", (), "둘레에서 확인한 사실"),
    ] * 2
    assert summary["unknown_accuracy"] == 0.25 and summary["unknown_correct"] == 1
    assert summary["unknown_accuracy_v2"] == 0.5 and summary["unknown_correct_v2"] == 2
    assert evaluation.question_correct(details[1]) is True
    assert evaluation.question_correct({"unknown_correct": False}) is False  # 새 규칙 전 보고서


def test_partial_without_not_found_is_wrong_without_calling_judge() -> None:
    judge = FakeUnknownJudge()
    summary = run([reply("partial", not_found=())], judge)
    assert judge.calls == []
    details = summary["details"]
    assert isinstance(details, list) and details[0]["unknown_correct_v2"] is False


def test_unknown_judge_failure_leaves_new_rule_unjudged() -> None:
    # 평소 채점은 한 번 더 시도한다. 두 번 다 실패해야 판정 실패다.
    judge = FakeUnknownJudge((RuntimeError("x"), RuntimeError("y")))
    summary = run([reply("partial")], judge)
    details = summary["details"]
    assert isinstance(details, list)
    assert details[0]["unknown_correct_v2"] is None and details[0]["judge_failed"] is True
    assert summary["judge_failed"] == 1 and summary["unknown_accuracy_v2"] is None


def test_failed_run_is_wrong_under_both_rules() -> None:
    def broken(q: str, h: object) -> RunResult:
        raise RuntimeError("실패")

    summary = evaluation.evaluate([unknown_question("a")], broken, judge=judges(FakeUnknownJudge()))
    details = summary["details"]
    assert isinstance(details, list)
    assert details[0]["unknown_correct"] is False and details[0]["unknown_correct_v2"] is False


@pytest.mark.parametrize(
    ("text", "check"),
    [
        ('{"asserted": false}', "named"),
        ('{"named": "yes"}', "named"),
        ("named true", "named"),
        ('{"asserted": 1}', "asserted"),
    ],
)
def test_unknown_judgement_format_is_checked(text: str, check: evaluation.UnknownCheck) -> None:
    with pytest.raises(ValueError):
        evaluation.parse_unknown_judgement(text, check)


def test_unknown_judgement_inputs_keep_each_condition_to_its_own_data() -> None:
    named = evaluation.UnknownRequest("named", "질문", not_found=("값",), answer="답")
    asserted = evaluation.UnknownRequest("asserted", "질문", not_found=("값",), answer="답 [1](#cite-1)")
    assert json.loads(named.prompt_input()) == {"question": "질문", "not_found": ["값"]}
    assert json.loads(asserted.prompt_input()) == {"question": "질문", "answer": "답"}
    assert (named.prompt_name, asserted.prompt_name) == ("qa_eval_unknown_named", "qa_eval_unknown_asserted")
    assert evaluation.parse_unknown_judgement('```json\n{"named": true}\n```', "named") is True
    assert evaluation.parse_unknown_judgement('{"asserted": false}', "asserted") is False


def _row(qid: str, outcome: str, *, old: bool) -> dict[str, object]:
    turn = {"question": "합성 질문", "answer_md": "둘레 사실 [1](#cite-1)", "outcome": outcome}
    turn["not_found"] = ["평가차 차대번호"]
    score = {
        "unknown": outcome == "unknown",
        "unknown_correct": old,
        "judged_correct": None,
        "answer_correct": None,
        "citation_correct": None,
        "judge_failed": False,
        "failed": False,
        "seconds": 1.0,
        "calls": 2,
        "unsourced_units": 0,
    }
    return {"id": qid, "type": "near_miss_unknown", "turns": [turn], "score": score}


def test_rejudge_adds_new_rule_without_question_file_and_keeps_original(tmp_path) -> None:
    report = tmp_path / "r.jsonl"
    rows = [_row("u", "unknown", old=True), _row("p", "partial", old=False), _row("a", "answered", old=False)]
    original = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)
    report.write_text(original, encoding="utf-8")
    judge = FakeUnknownJudge((True, False))
    out, summary = evaluation.rejudge_report(report, judges(judge))
    assert report.read_text(encoding="utf-8") == original
    scores = {r["id"]: r["score"] for r in map(json.loads, out.read_text(encoding="utf-8").splitlines())}
    assert {k: (s["unknown_correct"], s["unknown_correct_v2"]) for k, s in scores.items()} == {
        "u": (True, True),
        "p": (False, True),
        "a": (False, False),
    }
    assert len(judge.calls) == 2 and summary["unknown_correct_v2"] == 2


def test_track_uses_new_rule_and_shows_old_rule_expected(tmp_path) -> None:
    rows = [_row("p", "partial", old=False), _row("u", "unknown", old=True)]
    rows[0]["score"]["unknown_correct_v2"] = True  # type: ignore[index]
    rows[1]["score"]["unknown_correct_v2"] = True  # type: ignore[index]
    path = tmp_path / "r.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    summary = tracking.summarize(tracking.tally([path]))
    assert summary["expected_correct"] == 2 and summary["expected_correct_old_unknown"] == 1
    assert summary["by_type"]["near_miss_unknown"]["expected_correct_old_unknown"] == 1
    base = tracking.tally([path])
    compared = tracking.compare(base, base)
    assert compared["expected_delta"] == 0 and compared["expected_delta_old_unknown"] == 0


def test_aggregate_counts_new_rule_per_type_and_question() -> None:
    runs = [
        run([reply("partial")], FakeUnknownJudge((True, False))),
        run([reply("partial")], FakeUnknownJudge((False, False))),
    ]
    value = evaluation.aggregate(runs)
    assert value["per_question"]["0"]["correct"] == 1
    assert value["by_type"]["unresolved"]["unknown_correct"]["mean"] == 0
    assert value["by_type"]["unresolved"]["unknown_correct_v2"]["mean"] == 0.5


def test_cli_summary_shows_new_rule_with_old_rule_in_parentheses(capsys: pytest.CaptureFixture[str]) -> None:
    from mailmgr.app import cli

    judge = FakeUnknownJudge((True, False))
    summary = run([reply("unknown"), reply("partial"), reply("answered"), reply("answered")], judge)
    cli._print_summary(summary)
    output = capsys.readouterr().out
    assert "모름 정확 50.0%(옛 규칙 25.0%)" in output
    assert "모름 정확 2(옛 규칙 1)/4문항" in output
