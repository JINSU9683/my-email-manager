"""v1.2 답 모양별 채점(질문 탭 설계 "v1.2 답 모양별 채점")."""

import json
from dataclasses import replace
from datetime import datetime

import pytest

from mailmgr.app.qa_read import QaReader
from mailmgr.core.llm.gateway import LlmResult
from mailmgr.features.qa import evaluation, tracking
from mailmgr.features.qa.domain.answer import Answer, Citation
from mailmgr.features.qa.domain.ledger import Ledger
from mailmgr.features.qa.graph import RunResult, run
from mailmgr.features.qa.summary_scoring import SummaryJudgement

from .conftest import add_mail
from .fakes import setup, tool


def run_result(text, citations=(), outcome="answered", not_found=()):
    answer = Answer(text, tuple(citations), (), outcome, 0, tuple(not_found))
    return RunResult(answer, Ledger(), {}, 2, 4, 0)


def cite(number, mail_id):
    return Citation(number, "mail", mail_id)


class Judge:
    """사실 판정은 `fact`를, 요약 판정은 적어 둔 요점 줄과 단정한 금지 항목을 돌려준다."""

    def __init__(self, fact=True, lines=None, asserted=()):
        self.fact_value, self.lines, self.asserted = fact, lines or {}, set(asserted)
        self.requests = []

    def judges(self):
        def fact(question, expected, answer):
            return self.fact_value

        def summary(request):
            self.requests.append(request)
            return SummaryJudgement(
                {n: self.lines.get(n) for n in request.points},
                {n: n in self.asserted for n in range(1, len(request.forbidden) + 1)},
            )

        return evaluation.Judges(fact, summary_primary=summary)


def sample(store, tmp_path, items, name="qa.json"):
    """messages.jsonl의 M1~M5를 메일 1~5에 잇고 문항 파일을 읽는다."""
    lines = []
    for n in range(1, 6):
        if not store.writer.execute("SELECT 1 FROM mail WHERE id=?", (n,)).fetchone():
            add_mail(store.writer, n)
        store.writer.execute("UPDATE mail SET internet_message_id=? WHERE id=?", (f"<m{n}@x>", n))
        lines.append(
            dict(
                id=f"M{n}",
                internet_message_id=f"<m{n}@x>",
                subject=f"제목{n}",
                sent_at="2026-08-31T09:00:00+09:00",
                **{"from": {"name": f"보낸이{n}"}},
            )
        )
    (tmp_path / "messages.jsonl").write_text(
        "\n".join(json.dumps(line, ensure_ascii=False) for line in lines), encoding="utf-8"
    )
    path = tmp_path / name
    path.write_text(json.dumps(items, ensure_ascii=False), encoding="utf-8")
    return path


def point(text, keywords, mail="M1", required=True, **extra):
    return dict(
        text=text,
        required=required,
        keywords=keywords,
        evidence=[dict(message_id=mail, location="new_body")],
        **extra,
    )


def item(kind, **fields):
    base = dict(id="Q", type="t", answer_kind=kind, question="합성 질문", evidence=[{"message_id": "M1"}])
    return {**base, **fields}


def evaluate(store, path, replies, judge=None, **kwargs):
    questions = evaluation.load_questions(store.writer, [path], **kwargs)
    queue = iter(replies)
    return evaluation.evaluate(questions, lambda q, h: next(queue), judge=(judge or Judge()).judges())


def only(report):
    return report["details"][0]


def test_fact_with_literal_match_still_fails_when_forbidden_value_is_asserted(qa_store, tmp_path):
    path = sample(
        qa_store,
        tmp_path,
        [item("fact", must_contain=["5/8"], forbidden=[dict(text="5/6", kind="old_value")])],
    )
    reply = run_result("마감은 5/8이고 5/6입니다. [1](#cite-1)", [cite(1, 1)])
    judge = Judge(asserted=[1])
    got = evaluate(qa_store, path, [reply], judge)
    assert only(got)["judged_correct"] is False and only(got)["forbidden_asserted"] == 1
    assert [f.text for f in judge.requests[0].forbidden] == ["5/6"] and judge.requests[0].points == {}
    got = evaluate(qa_store, path, [reply], Judge())
    assert only(got)["judged_correct"] is True and only(got)["forbidden_asserted"] == 0


def test_unknown_question_only_counts_asserted_forbidden_values(qa_store, tmp_path):
    path = sample(
        qa_store,
        tmp_path,
        [
            dict(
                id="Q",
                type="near_miss_unknown",
                answer_kind="fact",
                question="합성 질문",
                forbidden=[dict(text="근처 값", kind="other_topic")],
            )
        ],
    )
    reply = run_result("근처 값이 참고입니다.", outcome="unknown")
    got = evaluate(qa_store, path, [reply], Judge(asserted=[1]))
    assert only(got)["unknown_correct"] is True and only(got)["forbidden_asserted"] == 1


def test_points_without_must_contain_load_with_v12_locations_and_kinds(qa_store, tmp_path):
    path = sample(
        qa_store,
        tmp_path,
        [
            item(
                "points",
                points=[point("누유 발생", ["누유"]), point("대책 변경", ["아노다이징"], "M2")],
                forbidden=[dict(text="옛 대책", kind="not_decided")],
            )
        ],
    )
    reply = run_result("누유가 났고 아노다이징으로 바꿉니다. [1](#cite-1)", [cite(1, 1)])
    got = evaluate(qa_store, path, [reply])
    assert only(got)["summary_passed"] is True and only(got)["summary_required_all"] is True


def test_mail_list_counts_direct_citations_but_not_query_citations(qa_store, tmp_path):
    path = sample(
        qa_store,
        tmp_path,
        [item("mail_list", expected_mails=[{"message_id": "M1"}, {"message_id": "M2"}])],
    )
    direct = run_result("- 첫째 [1](#cite-1)\n- 둘째 [2](#cite-2)", [cite(1, 1), cite(2, 2)])
    judge = Judge()
    got = evaluate(qa_store, path, [direct], judge)
    assert only(got)["summary_passed"] is True and judge.requests == []
    query = run_result("두 통입니다. [1](#cite-1)", [Citation(1, "query", None, mail_ids=(1, 2))])
    judge = Judge()
    got = evaluate(qa_store, path, [query], judge)
    assert only(got)["summary_passed"] is False and only(got)["summary_coverage"] == 0
    assert "제목1" in judge.requests[0].points[1].text and "보낸이1" in judge.requests[0].points[1].text


@pytest.mark.parametrize(("covered", "passed"), [(4, True), (3, False)])
def test_mail_list_needs_four_of_five(qa_store, tmp_path, covered, passed):
    path = sample(
        qa_store, tmp_path, [item("mail_list", expected_mails=[{"message_id": f"M{n}"} for n in range(1, 6)])]
    )
    reply = run_result(
        "\n".join(f"- 줄{n} [{n}](#cite-{n})" for n in range(1, covered + 1)),
        [cite(n, n) for n in range(1, covered + 1)],
    )
    assert only(evaluate(qa_store, path, [reply]))["summary_passed"] is passed


def test_mail_list_of_three_needs_all_and_no_forbidden_mail(qa_store, tmp_path):
    path = sample(
        qa_store,
        tmp_path,
        [
            item(
                "mail_list",
                expected_mails=[{"message_id": "M1"}, {"message_id": "M2"}],
                forbidden_mails=["M3"],
            )
        ],
    )
    one = run_result("- 첫째 [1](#cite-1)", [cite(1, 1)])
    assert only(evaluate(qa_store, path, [one]))["summary_passed"] is False
    both = run_result("- 첫째 [1](#cite-1)\n- 둘째 [2](#cite-2)", [cite(1, 1), cite(2, 2)])
    got = evaluate(qa_store, path, [both], Judge(asserted=[1]))
    assert only(got)["summary_passed"] is False and only(got)["summary_wrong_points"] == 1


def people(tmp_path):
    rows = [
        dict(id="a", names=["정하은"], dept="열설계팀", addresses=["he@x"], display_names=["정하은 책임"]),
        dict(id="b", names=["최민재"], dept="구매팀", addresses=["mj@x"], display_names=[]),
    ]
    (tmp_path / "people.json").write_text(json.dumps(dict(people=rows)), encoding="utf-8")


def test_people_list_needs_every_person_and_no_forbidden_person(qa_store, tmp_path):
    people(tmp_path)
    path = sample(qa_store, tmp_path, [item("people_list", expected_people=["a"], forbidden_people=["b"])])
    reply = run_result("정하은 책임이 안 보냈습니다. [1](#cite-1)", [cite(1, 1)])
    judge = Judge(lines={1: 1})
    got = evaluate(qa_store, path, [reply], judge)
    assert only(got)["summary_passed"] is True
    assert "열설계팀" in judge.requests[0].points[1].text and "he@x" in judge.requests[0].points[1].text
    assert "최민재" in judge.requests[0].forbidden[0].text
    assert (
        only(evaluate(qa_store, path, [reply], Judge(lines={1: 1}, asserted=[1])))["summary_passed"] is False
    )


def table_item():
    cells = [point(f"행 {n}: 값{n}", [f"값{n}"], cell=dict(row="r", col=str(n))) for n in range(1, 4)]
    cells.append(point("행 4: 확인 못 함", ["확인 못 함", "행4"], cell=dict(row="r", col="4")))
    return item("table", points=cells, forbidden=[dict(text="옛 값", kind="old_value")])


def test_table_needs_three_quarters_of_cells_and_counts_not_found(qa_store, tmp_path):
    path = sample(qa_store, tmp_path, [table_item()])
    reply = run_result("값1 값2 [1](#cite-1)", [cite(1, 1)], not_found=["행4 값"])
    got = evaluate(qa_store, path, [reply])
    assert only(got)["summary_coverage"] == 0.75 and only(got)["summary_passed"] is True
    reply = run_result("값1 값2 [1](#cite-1)", [cite(1, 1)])
    assert only(evaluate(qa_store, path, [reply]))["summary_passed"] is False


def followup(turns):
    return dict(id="F", type="followup", needs=["period"], turns=turns)


def turn(kind, **fields):
    return dict(question="합성 질문", answer_kind=kind, evidence=[{"message_id": "M1"}], **fields)


def test_three_turn_followup_is_correct_only_when_every_turn_is(qa_store, tmp_path):
    path = sample(
        qa_store,
        tmp_path,
        [
            followup(
                [
                    turn("fact", must_contain=["가"]),
                    turn("points", points=[point("나 발생", ["나"])]),
                    turn("mail_list", expected_mails=[{"message_id": "M1"}]),
                ]
            )
        ],
    )

    def replies(first):
        return [run_result(f"{text} [1](#cite-1)", [cite(1, 1)]) for text in (first, "나", "다")]

    got = evaluate(qa_store, path, replies("가"))
    assert only(got)["judged_correct"] is True and got["outcomes"]["F"]["judged"] is True
    got = evaluate(qa_store, path, replies("틀림"), Judge(fact=False))
    assert only(got)["judged_correct"] is False


def test_report_keeps_answer_kind_needs_and_turn_scores(qa_store, tmp_path):
    path = sample(
        qa_store,
        tmp_path,
        [followup([turn("fact", must_contain=["가"]), turn("fact", must_contain=["가"])])],
    )
    questions = evaluation.load_questions(qa_store.writer, [path])
    report = tmp_path / "r.jsonl"
    batch = evaluation.answer_all(
        questions, lambda q, h: run_result("가 [1](#cite-1)", [cite(1, 1)]), report=report
    )
    evaluation.judge_pending_rows(batch, Judge().judges())
    row = json.loads(report.read_text(encoding="utf-8"))
    assert row["needs"] == ["period"] and row["answer_kind"] == "fact"
    assert [t["correct"] for t in row["turn_scores"]] == [True, True]


@pytest.mark.parametrize(("at", "expected"), [("base", "옛"), ("final", "새")])
def test_timepoint_question_reads_the_chosen_side(qa_store, tmp_path, at, expected):
    side = lambda text: dict(  # noqa: E731
        answer_kind="fact", must_contain=[text], evidence=[{"message_id": "M1"}]
    )
    path = sample(
        qa_store,
        tmp_path,
        [dict(id="T", type="timepoint", question="합성 질문", at=dict(base=side("옛"), final=side("새")))],
    )
    [loaded] = evaluation.load_questions(qa_store.writer, [path], at=at)
    assert loaded.turns[0].must_contain == (expected,)


def test_reference_now_comes_from_manifest_or_timepoint_side(tmp_path):
    path = tmp_path / "qa.json"
    path.write_text("[]", encoding="utf-8")
    assert evaluation.reference_now([path]) is None
    (tmp_path / "manifest.json").write_text(
        json.dumps(dict(reference_now="2026-09-04T09:00:00+09:00")), encoding="utf-8"
    )
    assert evaluation.reference_now([path]).isoformat() == "2026-09-04T09:00:00+09:00"
    path.write_text(
        json.dumps(
            [dict(id="T", type="timepoint", at=dict(base=dict(reference_now="2026-08-21T09:00:00+09:00")))]
        ),
        encoding="utf-8",
    )
    assert evaluation.reference_now([path], at="base").isoformat() == "2026-08-21T09:00:00+09:00"
    other = tmp_path / "other"
    other.mkdir()
    (other / "manifest.json").write_text(
        json.dumps(dict(reference_now="2027-01-01T09:00:00+09:00")), encoding="utf-8"
    )
    (other / "qa.json").write_text("[]", encoding="utf-8")
    path.write_text("[]", encoding="utf-8")
    with pytest.raises(ValueError, match="기준 시각"):
        evaluation.reference_now([path, other / "qa.json"])


def test_unreplied_window_counts_back_from_the_reference_time(qa_store):
    add_mail(qa_store.writer, 1, date="2026-08-30T00:00:00Z")

    def candidates(now):
        reader = QaReader(qa_store.writer, qa_store.data_dir, qa_store.config, now=lambda: now)
        return [c.row.mail_id for c in reader.unreplied_candidates(days=30)]

    assert candidates(datetime.fromisoformat("2026-09-04T09:00:00+09:00")) == [1]
    assert candidates(datetime.fromisoformat("2026-11-26T09:00:00+09:00")) == []


def test_main_instructions_use_the_reference_time():
    deps = setup(LlmResult("직접 답", 1, "fake", "fake"), tool("submit_answer", answer="", not_found=[]))
    today = datetime.fromisoformat("2026-09-04T09:00:00+09:00")
    run("합성 질문", deps=replace(deps, now=lambda: today))
    assert any("오늘: 2026-09-04T09:00:00+09:00 요일: 금" in m.text for m in deps.llm.calls[0][1])


def test_track_groups_by_answer_kind_and_need(tmp_path):
    path = tmp_path / "r.jsonl"
    rows = [
        dict(id="a", type="t", answer_kind="fact", needs=["period"], score=dict(judged_correct=True)),
        dict(id="b", type="t", answer_kind="mail_list", needs=["period"], score=dict(summary_passed=False)),
    ]
    path.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
    got = tracking.summarize(tracking.tally([path]))
    assert got["by_answer_kind"]["mail_list"]["expected_correct"] == 0
    assert got["by_need"]["period"]["questions"] == 2 and got["by_need"]["period"]["expected_correct"] == 1


def test_timepoint_without_evidence_is_scored_by_the_expected_words(qa_store, tmp_path):
    side = dict(answer_kind="fact", must_contain=["확인 못 함"], evidence=[])
    path = sample(
        qa_store, tmp_path, [dict(id="T", type="timepoint", question="합성 질문", at=dict(base=side))]
    )
    reply = run_result("적용일은 확인 못 함 상태입니다. [1](#cite-1)", [cite(1, 1)])
    got = evaluate(qa_store, path, [reply], at="base")
    assert only(got)["unknown_correct"] is None and only(got)["judged_correct"] is True
