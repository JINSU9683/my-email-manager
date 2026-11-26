import json
from dataclasses import replace

import pytest

from mailmgr.features.qa import evaluation, summary_scoring
from mailmgr.features.qa import store as persistence
from mailmgr.features.qa.domain.answer import Citation

from .conftest import add_mail
from .test_evaluation import question, result


@pytest.fixture
def summary_file(qa_store, tmp_path):
    for mid in (10, 20):
        add_mail(qa_store.writer, mid)
        qa_store.writer.execute("UPDATE mail SET internet_message_id=? WHERE id=?", (f"<mail-{mid}@x>", mid))
    (tmp_path / "messages.jsonl").write_text(
        "".join(
            json.dumps(dict(id=f"m{mid}", internet_message_id=f"<MAIL-{mid}@X>")) + "\n" for mid in (10, 20)
        ),
        encoding="utf-8",
    )
    points = [
        dict(
            text=f"요점 {i}",
            required=i <= 5,
            keywords=[f"값 {i}"],
            evidence=[dict(message_id=f"m{10 if i % 2 else 20}", location="body")],
        )
        for i in range(1, 7)
    ]
    payload = dict(
        id="summary",
        type="thread_summary",
        question="합성 요약 질문",
        answer="합성 모범 답",
        must_contain=["채점에 쓰면 안 되는 문자열"],
        evidence=[dict(message_id=f"m{mid}", location="body") for mid in (10, 20)],
        points=points,
        forbidden=[],
    )
    path = tmp_path / "questions.json"

    def load():
        path.write_text(json.dumps([payload], ensure_ascii=False), encoding="utf-8")
        return evaluation.load_qa_file(path, qa_store.writer)[0]

    return payload, load


@pytest.mark.parametrize(
    "defect",
    ["points", "required", "keywords", "empty_evidence", "evidence", "location", "forbidden", "scope"],
)
def test_summary_rejects_malformed_file(summary_file, defect):
    raw, load = summary_file
    if defect == "points":
        raw["points"] = []
    elif defect == "required":
        for point in raw["points"]:
            point["required"] = False
    elif defect == "keywords":
        raw["points"][0]["keywords"] = []
    elif defect == "empty_evidence":
        raw["points"][0]["evidence"] = []
    elif defect == "evidence":
        raw["points"][0]["evidence"][0]["message_id"] = "missing"
    elif defect == "location":
        raw["points"][0]["evidence"][0]["location"] = "unknown"
    elif defect == "forbidden":
        raw["forbidden"] = [dict(text="옛 값", kind="unknown")]
    else:
        raw.update(type="vehicle_digest", scope={"vehicle": "차종", "code": "X", "aliases": "잘못된 형식"})
    with pytest.raises(ValueError, match="평가 문항 파일과 근거 메일을 확인하세요"):
        load()


@pytest.mark.parametrize("points, required, keywords, forbidden", [(1, 1, 1, 0), (9, 7, 5, 5)])
def test_summary_accepts_counts_allowed_by_design(summary_file, points, required, keywords, forbidden):
    raw, load = summary_file
    evidence = raw["points"][0]["evidence"]
    raw["points"] = [
        dict(
            text=f"요점 {i}",
            required=i < required,
            keywords=[f"키워드 {i}-{j}" for j in range(keywords)],
            evidence=evidence,
        )
        for i in range(points)
    ]
    raw["forbidden"] = [dict(text=f"옛 값 {i}", kind="old_value") for i in range(forbidden)]

    spec = load().summary
    assert spec is not None
    assert len(spec.points) == points
    assert sum(point.required for point in spec.points) == required
    assert all(len(point.keywords) == keywords for point in spec.points)
    assert len(spec.forbidden) == forbidden


def test_summary_splits_units_and_resolves_mail_and_query_citations(summary_file):
    raw, load = summary_file
    raw.update(type="vehicle_digest", scope={"vehicle": "합성 차종", "code": "X1", "aliases": ["X"]})
    answer = "[지금 상태]\n\n값 1 [1](#cite-1-0), [2](#cite-2). 값 2 [3](#cite-3)\n값 3"
    run = result(answer)
    citations = (Citation(1, "mail", 10), Citation(2, "query", mail_ids=(10, 20)), Citation(3, "mail", 30))
    run = replace(run, answer=replace(run.answer, citations=citations))
    row = evaluation.answer_all([load()], lambda *_: run).rows["summary"]
    assert [unit["n"] for unit in row["summary_units"]] == [1, 2, 3]
    assert [list(unit["mail_ids"]) for unit in row["summary_units"]] == [[10, 20], [30], []]
    assert [unit["text"] for unit in row["summary_units"]] == ["값 1.", "값 2", "값 3"]
    assert row["score"]["unsourced_units"] == 1


def test_summary_keyword_only_never_enters_judge_queue(summary_file):
    raw, load = summary_file
    raw["points"][0]["keywords"] = ["ALPHA BETA", "1200"]
    answer = "**AlphaBeta** `1,200` [1](#cite-1)\n" + "\n".join(f"값 {i} [1](#cite-1)" for i in range(2, 7))
    batch = evaluation.answer_all([load()], lambda *_: result(answer, ids=(10,)))
    row = batch.rows["summary"]
    assert not row["score"].get("judge_pending")
    assert row["score"]["summary_passed"] is True
    assert {point["method"] for point in row["summary_points"]} == {"keyword"}
    evaluation.judge_pending_rows(batch, lambda *_: pytest.fail("판정 대상이 아님"))


def _request(points: int = 3, forbidden: int = 2, units: int = 4) -> summary_scoring.SummaryRequest:
    point = summary_scoring.SummaryPoint("요점", True, ("요점",), (1,))
    return summary_scoring.SummaryRequest(
        "질문",
        {n: point for n in range(1, points + 1)},
        tuple(summary_scoring.ForbiddenPoint("옛 값", "old_value") for _ in range(forbidden)),
        tuple(summary_scoring.SummaryUnit(n, f"단위 {n}", (1,)) for n in range(1, units + 1)),
    )


def test_summary_judgement_reads_missing_items_as_not_covered_or_not_asserted():
    # 작은 채점 모델은 다룬 요점만 적는다(2026-11-19 gemma4 첫 측정). 빠진 항목은 "아님"이다.
    text = json.dumps(
        {"points": [{"n": 2, "covered": True, "line": 3}], "forbidden": [{"n": 2, "asserted": True}]}
    )
    judgement = summary_scoring.parse_summary_judgement(text, _request())
    assert judgement.points == {1: None, 2: 3, 3: None}
    assert judgement.forbidden == {1: False, 2: True}


def test_summary_judgement_out_of_range_line_counts_as_not_covered():
    text = json.dumps(
        {
            "points": [{"n": 1, "covered": True, "line": 7}, {"n": 2, "covered": True, "line": 4}],
            "forbidden": [],
        }
    )
    assert summary_scoring.parse_summary_judgement(text, _request()).points == {1: None, 2: 4, 3: None}


@pytest.mark.parametrize(
    "payload",
    [
        {"points": [{"n": 5, "covered": True, "line": 2}], "forbidden": []},
        {
            "points": [{"n": 1, "covered": True, "line": 2}, {"n": 1, "covered": False, "line": None}],
            "forbidden": [],
        },
        {"points": [{"n": 1, "covered": "yes", "line": 2}], "forbidden": []},
        {"points": [], "forbidden": [{"n": 3, "asserted": False}]},
        {"points": []},
    ],
)
def test_summary_judgement_rejects_unsent_duplicate_or_malformed_items(payload):
    with pytest.raises(ValueError):
        summary_scoring.parse_summary_judgement(json.dumps(payload), _request())


@pytest.mark.parametrize("sent", [0, 2])
def test_summary_judgement_ignores_unsent_numbers_when_every_sent_item_is_there(sent):
    # 네모트론은 보낸 요점이 없어도(모두 글자 일치로 정해짐) 요점 1~N을 지어 적었다. 보낸 번호를 모두
    # 적었으면 보내지 않은 번호는 판정에 쓰이지 않으므로 무시한다
    # (2026-11-26 v1.2 기준선: 요약 채점 호출의 약 30% 실패).
    extra = [{"n": n, "covered": True, "line": 1} for n in range(sent + 1, sent + 4)]
    points = [{"n": n, "covered": n == 1, "line": 2 if n == 1 else None} for n in range(1, sent + 1)]
    text = json.dumps({"points": points + extra, "forbidden": [{"n": 1, "asserted": True}]})
    judgement = summary_scoring.parse_summary_judgement(text, _request(points=sent, forbidden=1))
    assert judgement.points == ({1: 2, 2: None} if sent else {})
    assert judgement.forbidden == {1: True}


def test_summary_judgement_accepts_an_identical_repeated_item():
    item = {"n": 1, "covered": True, "line": 2}
    text = json.dumps({"points": [item, {"n": 2, "covered": False, "line": None}, item], "forbidden": []})
    assert summary_scoring.parse_summary_judgement(text, _request(points=2, forbidden=0)).points == {
        1: 2,
        2: None,
    }


def test_summary_unsent_point_number_is_a_judge_failure(summary_file):
    raw, load = summary_file
    raw["points"].pop()
    batch = evaluation.answer_all([load()], lambda *_: result("값 1 · 값 2 · 값 3 · 값 4"))

    def judge(request):
        bad = [{"n": 99, "covered": True, "line": 1}]
        return summary_scoring.parse_summary_judgement(json.dumps(dict(points=bad, forbidden=[])), request)

    evaluation.judge_pending_rows(batch, evaluation.Judges(lambda *_: True, summary_primary=judge))
    score = evaluation.finish(batch)
    assert score["summary_scored"] == 0 and score["summary_required_coverage"] is None
    assert score["judge_failed"] == 1


@pytest.mark.parametrize(
    "other, asserted, passed", [(False, False, True), (False, True, False), (True, False, False)]
)
def test_summary_pass_boundary_and_matching_line_citations(summary_file, other, asserted, passed):
    raw, load = summary_file
    raw["forbidden"] = [dict(text="변경 전 값", kind="old_value")]
    answer = "값 1 [1](#cite-1)\n값 2 [1](#cite-1)\n값 3 [1](#cite-1)\n바뀐 표현 [2](#cite-2)"

    def judge(request):
        hit = not other
        points = [
            dict(n=n, covered=n in (4, 5) and hit, line=4 if n in (4, 5) and hit else None) for n in (4, 5, 6)
        ]
        payload = dict(points=points, forbidden=[dict(n=1, asserted=asserted)])
        return summary_scoring.parse_summary_judgement(f"```json\n{json.dumps(payload)}\n```", request)

    evaluated = evaluation.evaluate(
        [load()],
        lambda *_: result(answer, ids=(10, 20)),
        judge=evaluation.Judges(lambda *_: True, summary_primary=judge),
    )
    # 요점 6개(필수 5 + 선택 1). 다룸: 키워드 1~3, 판정 4·5(other면 없음).
    assert evaluated["summary_passed"] == int(passed)
    assert evaluated["summary_coverage"] == (3 / 6 if other else 5 / 6)
    assert evaluated["summary_required_coverage"] == (0.6 if other else 1.0)
    assert evaluated["summary_wrong_points"] == asserted
    assert evaluated["summary_citation_accuracy"] == (2 / 3 if other else 3 / 5)


def test_summary_uses_its_own_external_mode_and_fallback_under_local_fact_judging(summary_file):
    _, load = summary_file
    answer = "값 1 [1](#cite-1)\n값 2 [1](#cite-1)\n값 3 [1](#cite-1)\n바뀐 표현 [1](#cite-1)"
    batch = evaluation.answer_all([load()], lambda *_: result(answer, ids=(10,)))

    def broken(request):
        raise RuntimeError("usage limit")

    def backup(request):
        return summary_scoring.SummaryJudgement({n: 4 for n in request.points}, {})

    judges = evaluation.Judges(
        lambda *_: pytest.fail("사실 문항 판정이 아님"),
        summary_primary=broken,
        summary_backup=backup,
        summary_mode="external",
    )
    evaluation.judge_pending_rows(batch, judges)
    row = batch.rows["summary"]
    assert row["score"]["judge_by"] == "backup" and row["score"]["summary_passed"] is True


@pytest.mark.parametrize(
    "required_hit, optional_hit, wrong, passed",
    [
        (2, 6, 0, True),  # 전체 8/10, 필수 2/3
        (1, 7, 0, False),  # 전체 8/10이지만 필수 1/3 < 0.5 과락
        (3, 4, 0, False),  # 전체 7/10 < 0.75
        (3, 5, 0, True),  # 전체 0.8, 필수 1.0
        (3, 7, 1, False),  # 틀린 요점 1개
    ],
)
def test_summary_pass_needs_75_percent_points_50_percent_required_and_no_wrong(
    required_hit, optional_hit, wrong, passed
):
    points = tuple(summary_scoring.SummaryPoint(f"필수 {i}", True, ("k",), (1,)) for i in range(3)) + tuple(
        summary_scoring.SummaryPoint(f"선택 {i}", False, ("k",), (1,)) for i in range(7)
    )
    spec = summary_scoring.SummarySpec(points, (summary_scoring.ForbiddenPoint("옛 값", "old_value"),))
    units = (summary_scoring.SummaryUnit(1, "단위", (1,)),)
    covered = list(range(1, required_hit + 1)) + list(range(4, 4 + optional_hit))
    lines = {n: (1 if n in covered else None) for n in range(1, 11)}
    metrics = summary_scoring.summary_metrics(spec, units, lines, {1: bool(wrong)})
    assert metrics["summary_passed"] is passed
    assert metrics["summary_coverage"] == (required_hit + optional_hit) / 10


def test_summary_excludes_normal_accuracy_and_saves_numeric_metrics(summary_file, qa_store):
    raw, load = summary_file
    raw["points"].pop()
    summary = load()
    summary_answer = "\n".join(f"값 {i} [1](#cite-1)" for i in range(1, 6))
    replies = iter([result(summary_answer, ids=(20,)), result("정답 [1](#cite-1)")])
    evaluated = evaluation.evaluate([summary, question(must=("정답",))], lambda *_: next(replies))
    assert evaluated["judged_accuracy"] == evaluated["answer_accuracy"] == evaluated["citation_accuracy"] == 1
    persistence.save_eval(qa_store.writer, evaluated)
    saved = persistence.get_eval(qa_store.writer)
    assert saved["by_type"]["thread_summary"]["summary_passed"] == 1
    assert saved["details"][0]["summary_passed"] is True
    assert evaluation.summarize(saved["details"])["summary_passed"] == 1
    stored_values = json.dumps(saved, ensure_ascii=False)
    assert "합성 요약 질문" not in stored_values and "keyword" not in stored_values


def test_summary_repeat_aggregates_coverage_and_sums_wrong_points(summary_file):
    raw, load = summary_file
    raw["points"].pop()
    raw["forbidden"] = [dict(text="옛 값", kind="old_value")]
    questions = [load()]
    answer = "\n".join(f"값 {i}" for i in range(1, 6))

    def run(asserted):
        def judge(request):
            return summary_scoring.parse_summary_judgement(
                json.dumps(dict(points=[], forbidden=[dict(n=1, asserted=asserted)])), request
            )

        return evaluation.evaluate(
            questions,
            lambda *_: result(answer),
            judge=evaluation.Judges(lambda *_: None, summary_primary=judge),
        )

    combined = evaluation.aggregate([run(False), run(True)])
    assert combined["summary_passed"] == {"mean": 0.5, "min": 0, "max": 1}
    assert combined["summary_required_coverage"] == {"mean": 1.0, "min": 1.0, "max": 1.0}
    assert combined["summary_wrong_points"] == 1
    assert combined["by_type"]["thread_summary"]["summary_passed"] == combined["summary_passed"]


@pytest.mark.parametrize("failed", [False, True])
def test_summary_empty_or_failed_answer_is_a_failed_summary(summary_file, failed):
    _, load = summary_file

    def run(*_):
        if failed:
            raise RuntimeError("실패")
        return result("[지금 상태]\n\n", outcome="unknown")

    evaluated = evaluation.evaluate([load()], run, judge=lambda *_: pytest.fail("판정 대상이 아님"))
    assert evaluated["summary_scored"] == 1 and evaluated["summary_passed"] == 0
    assert evaluated["summary_required_coverage"] == 0.0 and evaluated["judge_failed"] == 0


def test_summary_resume_keeps_unit_mail_ids_and_does_not_answer_again(summary_file, tmp_path):
    raw, load = summary_file
    raw["points"].pop()
    question = load()
    path = tmp_path / "summary.jsonl"
    answer = "값 1 [1](#cite-1)\n값 2 [2](#cite-2)\n값 3 [1](#cite-1)\n다른 표현 [2](#cite-2)"
    evaluation.answer_all([question], lambda *_: result(answer, ids=(10, 20)), report=path)

    def judge(request):
        return summary_scoring.parse_summary_judgement(
            '{"points":[{"n":4,"covered":true,"line":4},{"n":5,"covered":false,"line":null}],"forbidden":[]}',
            request,
        )

    evaluated = evaluation.evaluate(
        [question],
        lambda *_: pytest.fail("답변을 다시 받음"),
        report=path,
        resume=True,
        judge=evaluation.Judges(lambda *_: None, summary_primary=judge),
    )
    assert evaluated["summary_passed"] == 1 and evaluated["summary_citation_accuracy"] == 1.0
    row = json.loads(path.read_text(encoding="utf-8"))
    assert row["summary_points"][3] == dict(n=4, covered=True, line=4, method="judge")
