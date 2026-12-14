import json

import pytest

from mailmgr.features.qa import tracking
from mailmgr.features.qa.evaluation import question_correct


def row(qid, kind="body", *, judged=None, unknown=None, summary="absent", text="질문 글"):
    score = {"judged_correct": judged, "unknown_correct": unknown, "failed": False}
    if summary != "absent":
        score["summary_passed"] = summary
    return {"id": qid, "type": kind, "score": score, "turns": [{"question": text, "answer_md": "답 글"}]}


def write(path, rows):
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
    return path


@pytest.mark.parametrize(
    ("score", "expected"),
    [
        ({"unknown_correct": True, "judged_correct": False}, True),
        ({"unknown_correct": None, "judged_correct": False, "summary_passed": True}, False),
        ({"unknown_correct": None, "judged_correct": None, "summary_passed": True}, True),
        ({"unknown_correct": None, "judged_correct": None, "summary_passed": None}, None),
        ({"judged_correct": None}, None),
    ],
)
def test_question_correct_prefers_unknown_then_judged_then_summary(score, expected):
    assert question_correct(score) is expected


def test_group_counts_observations_classes_and_expected_correct(tmp_path):
    r1 = write(
        tmp_path / "a.r1.jsonl",
        [
            row("Q1", judged=True),
            row("Q2", judged=False),
            row("Q3", "unresolved", unknown=True),
            row("S1", "thread_summary", summary=None),
        ],
    )
    r2 = write(
        tmp_path / "a.r2.jsonl",
        [row("Q1", judged=True), row("Q2", judged=True), row("Q3", "unresolved", unknown=False)],
    )
    group = tracking.tally([r1, r2])
    assert group.questions["Q1"].correct == 2 and group.questions["Q1"].observed == 2
    assert group.questions["S1"].observed == 0
    got = tracking.summarize(group)
    assert got["files"] == ["a.r1.jsonl", "a.r2.jsonl"]
    assert got["questions"] == 4 and got["observations"] == 6
    assert got["expected_correct"] == pytest.approx(1 + 0.5 + 0.5)
    assert got["classes"] == {"always_correct": 1, "always_wrong": 0, "flaky": 2, "unjudged": 1}
    assert got["by_type"]["unresolved"]["classes"]["flaky"] == 1
    assert tracking.classify(0, 0) == "unjudged"
    assert tracking.classify(0, 3) == "always_wrong"


def test_last_line_wins_for_same_id_in_one_file_and_other_sets_join(tmp_path):
    dev = write(tmp_path / "dev.jsonl", [row("D1", judged=False), row("D1", judged=True)])
    test = write(tmp_path / "test.jsonl", [row("T1", judged=False)])
    group = tracking.tally([dev, test])
    assert (group.questions["D1"].correct, group.questions["D1"].observed) == (1, 1)
    assert set(group.questions) == {"D1", "T1"}


def test_track_reads_legacy_research_score(tmp_path):
    legacy = row("Q1", judged=True)
    legacy["score"]["research_over_two"] = 1
    group = tracking.tally([write(tmp_path / "legacy.jsonl", [legacy])])
    assert tracking.summarize(group)["classes"]["always_correct"] == 1


def test_compare_marks_gained_lost_and_base_flaky(tmp_path):
    base1 = write(
        tmp_path / "b1.jsonl", [row("Q1", judged=True), row("Q2", judged=False), row("Q3", judged=True)]
    )
    base2 = write(
        tmp_path / "b2.jsonl", [row("Q1", judged=False), row("Q2", judged=False), row("Q3", judged=True)]
    )
    new = write(
        tmp_path / "n.jsonl", [row("Q1", judged=True), row("Q2", judged=True), row("Q3", judged=False)]
    )
    got = tracking.compare(tracking.tally([base1, base2]), tracking.tally([new]))
    assert [(c["id"], c["base_flaky"]) for c in got["gained"]] == [("Q1", True), ("Q2", False)]
    assert [(c["id"], c["base_flaky"]) for c in got["lost"]] == [("Q3", False)]
    assert got["expected_delta"] == pytest.approx(2 - 1.5)
    assert got["by_type"]["body"] == {"base": 1.5, "new": 2.0}


def test_rejects_conflicting_types_and_malformed_rows(tmp_path):
    a = write(tmp_path / "a.jsonl", [row("Q1", "body", judged=True)])
    b = write(tmp_path / "b.jsonl", [row("Q1", "other", judged=True)])
    with pytest.raises(ValueError):
        tracking.tally([a, b])
    with pytest.raises(ValueError):
        tracking.compare(tracking.tally([a]), tracking.tally([b]))
    bad = tmp_path / "bad.jsonl"
    bad.write_text('{"id": "Q1"}\n', encoding="utf-8")
    with pytest.raises(ValueError):
        tracking.tally([bad])


def test_expand_globs_and_rejects_empty(tmp_path):
    write(tmp_path / "qa-dev-x.jsonl", [row("Q1", judged=True)])
    write(tmp_path / "qa-test-x.jsonl", [row("Q2", judged=True)])
    got = tracking.expand([str(tmp_path / "qa-*-x.jsonl")])
    assert [p.name for p in got] == ["qa-dev-x.jsonl", "qa-test-x.jsonl"]
    with pytest.raises(ValueError):
        tracking.expand([str(tmp_path / "none-*.jsonl")])
    with pytest.raises(ValueError):
        tracking.expand([str(tmp_path / "missing.jsonl")])


def test_cli_prints_ids_and_writes_json_without_text(tmp_path, capsys):
    from mailmgr.app import cli

    base = write(tmp_path / "b.jsonl", [row("Q1", judged=True, text="비밀 질문"), row("Q2", judged=True)])
    new = write(tmp_path / "n.jsonl", [row("Q1", judged=False, text="비밀 질문"), row("Q2", judged=True)])
    out = tmp_path / "track.json"
    cli.main(["qa", "track", "--base", str(base), "--new", str(new), "--json", str(out)])
    printed = capsys.readouterr().out
    assert "Q1" in printed and "잃음 1" in printed
    data = out.read_text(encoding="utf-8")
    assert "비밀" not in data and "답 글" not in data and "비밀" not in printed
    parsed = json.loads(data)
    assert parsed["compare"]["lost"][0]["id"] == "Q1"
    assert parsed["per_question"]["Q1"]["base"] == {"correct": 1, "observed": 1, "class": "always_correct"}


@pytest.mark.parametrize(
    "argv",
    [
        ["qa", "track"],
        ["qa", "track", "--base", "x.jsonl"],
        ["qa", "track", "--report", "x.jsonl", "--new", "y.jsonl"],
    ],
)
def test_cli_rejects_bad_option_mix(argv, tmp_path, monkeypatch):
    from mailmgr.app import cli

    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit) as exc:
        cli.main(argv)
    assert exc.value.code not in (0, None)


def test_cli_single_group_lists_flaky_and_wrong(tmp_path, capsys):
    from mailmgr.app import cli

    r1 = write(tmp_path / "r1.jsonl", [row("Q1", judged=True), row("Q2", judged=False)])
    r2 = write(tmp_path / "r2.jsonl", [row("Q1", judged=False), row("Q2", judged=False)])
    cli.main(["qa", "track", "--report", str(tmp_path / "r*.jsonl")])
    printed = capsys.readouterr().out
    assert "흔들림 1" in printed and "늘 틀림 1" in printed
    assert "Q1" in printed and "Q2" in printed
    assert r1.exists() and r2.exists()


def test_cli_survives_console_without_unicode(tmp_path, monkeypatch):
    """cp949 콘솔·파이프에 없는 글자(예: '−')가 있어도 명령이 죽지 않고 나머지 글은 그대로 나온다."""
    import io
    import sys

    from mailmgr.app import cli

    raw = io.BytesIO()
    console = io.TextIOWrapper(raw, encoding="cp949", errors="strict", write_through=True)
    monkeypatch.setattr(sys, "stdout", console)
    base = write(tmp_path / "b.jsonl", [row("Q1", judged=True)])
    new = write(tmp_path / "n.jsonl", [row("Q1", judged=False)])
    cli.main(["qa", "track", "--base", str(base), "--new", str(new)])
    console.flush()
    printed = raw.getvalue().decode("cp949")
    assert "비교(새 ? 기준)" in printed and "잃음 1" in printed
