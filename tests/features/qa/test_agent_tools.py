"""스레드 상태·글자 찾기·하위 질문 목록·계산 도구(2026-11-15)의 실행기 수준 시험."""

import json
from dataclasses import replace

import pytest

from mailmgr.features.qa.domain.answer import compose, parse_draft
from mailmgr.features.qa.domain.ledger import Ledger
from mailmgr.features.qa.domain.limits import Budget
from mailmgr.features.qa.ports import FileRef, MailText, RelatedThread
from mailmgr.features.qa.tools import DATA_BANNER, TOOL_RESULT_CHARS, Executor

from .fakes import BODY, row, setup, tool


def executor(deps, ledger=None):
    return Executor(deps, ledger or Ledger(), Budget(), lambda: None)


def thread_deps(count=4):
    deps = setup()
    deps.read.mails = {
        i: MailText(replace(row(i), sender_name=f"사람{i}", summary=f"요약 {i}"), (), BODY, ())
        for i in range(1, count + 1)
    }
    return deps


@pytest.mark.parametrize(
    "name,args",
    [
        ("thread_status", {}),
        ("thread_status", {"mail_id": 0}),
        ("thread_status", {"mail_id": 1, "view": "all"}),
        ("thread_status", {"mail_id": 1, "view": 1}),
        ("grep", {}),
        ("grep", {"pattern": ""}),
        ("grep", {"pattern": "x" * 501}),
        ("grep", {"pattern": "납품", "mail_ids": list(range(1, 22))}),
        ("grep", {"pattern": "납품", "mail_ids": ["1"]}),
        ("grep", {"pattern": "납품", "context": 11}),
        ("grep", {"pattern": "납품", "in": "files"}),
        ("sql_search", {}),
        ("sql_search", {"sql": ""}),
        ("plan", {"items": []}),
        ("plan", {"items": [{"text": "a", "done": False}] * 9}),
        ("plan", {"items": [{"text": "a"}]}),
        ("plan", {"items": [{"text": "a" * 121, "done": False}]}),
        ("plan", {"items": [{"text": "a", "done": False, "extra": 1}]}),
        ("calculate", {"expression": "1+1"}),
        ("calculate", {"expression": "x" * 201, "sources": []}),
        ("calculate", {"expression": "1+1", "sources": [0]}),
    ],
)
def test_invalid_arguments_are_rejected(name, args):
    deps = setup()
    ledger = Ledger()
    text = executor(deps, ledger).execute(tool(name, **args))
    assert "올바르지" in text and not ledger.numbers
    assert not getattr(deps.read, "grep_calls", [])


def test_thread_status_mails_lists_members_reply_target_and_last():
    deps = thread_deps(4)
    # 4번은 바로 앞(3번)이 아닌 1번에 회신했다. 2번은 바로 앞 1번에 회신했다.
    deps.read.parents = {2: 1, 3: 2, 4: 1}
    deps.read.related = [
        RelatedThread(
            7, "DC-link 커패시터 대체 업체 제안", "2026-04-23Z", 6, replace(row(9), summary="미결"), "subject"
        )
    ]
    ledger = Ledger()
    text = executor(deps, ledger).execute(tool("thread_status", mail_id=2, view="mails"))
    assert text.startswith(DATA_BANNER + "\n")
    lines = text.splitlines()
    assert lines[1].startswith("스레드 [1]: 납품 일정 1 | 참여: 사람1, 사람2, 사람3, 사람4 | 기간 ")
    assert "| 4통" in lines[1]
    assert lines[2].startswith("[2] ") and "요약(안내용): 요약 1" in lines[2]
    assert "회신 대상" not in lines[3]  # 바로 앞 메일에 회신
    assert lines[5].startswith("마지막 [5] ") and "(회신 대상 [2])" in lines[5]
    assert len(lines) == 6
    query = ledger.get(1)
    assert (query.kind, query.tool, query.label, query.mail_ids) == (
        "query",
        "thread_status",
        "스레드",
        (1, 2, 3, 4),
    )
    assert query.conditions == {"mail_id": 2, "view": "mails"}
    assert [(ledger.get(n).kind, ledger.get(n).mail_id) for n in range(2, 6)] == [
        ("meta", i) for i in range(1, 5)
    ]
    assert ledger.numbers == {1, 2, 3, 4, 5}


def test_thread_status_unknown_mail():
    deps = setup()
    ledger = Ledger()
    assert "스레드를 찾을 수 없음" in executor(deps, ledger).execute(tool("thread_status", mail_id=99))
    assert not ledger.numbers


def test_thread_status_drops_summaries_then_middle_mails():
    deps = thread_deps(30)
    deps.read.mails = {
        i: replace(m, row=replace(m.row, subject="긴 제목 " * 10, summary="요약 " * 50))
        for i, m in deps.read.mails.items()
    }
    text = executor(deps).execute(tool("thread_status", mail_id=1, view="mails"))
    assert len(text) <= TOOL_RESULT_CHARS
    assert "요약(안내용)" not in text
    assert "외 25통" in text
    assert text.count("\n[") + text.count("\n마지막 [") == 5
    assert "마지막 [" in text


def test_thread_status_without_card_uses_default_overview_and_has_no_items():
    deps = thread_deps(2)
    ledger = Ledger()
    run_tool = executor(deps, ledger)
    text = run_tool.execute(tool("thread_status", mail_id=1))
    assert "요약(안내용): 요약 2" in text and "요약 1" not in text
    assert "항목: 카드 없음" in text and "메일 2통 — 메일 줄은 view=mails" in text
    assert "관련 스레드 없음" in text
    assert ledger.get(1).conditions == {"mail_id": 1, "view": "overview"}
    assert ledger.get(2).mail_id == 2
    assert ledger.numbers == {1, 2}

    items = run_tool.execute(tool("thread_status", mail_id=1, view="items"))
    assert items.splitlines()[-1] == "항목 없음"
    assert ledger.get(3).conditions == {"mail_id": 1, "view": "items"}
    assert ledger.numbers == {1, 2, 3}


def test_grep_registers_citable_lines_newest_first_with_file_name():
    deps = setup()
    deps.read.mails[2] = MailText(
        replace(row(2), subject="시험 결과"),
        (),
        "결과 요약\nCISPR 25 방사성 방출(RE) 시험은 통과했습니다.",
        (FileRef("h1", 5, "결과표.xlsx", "attachment", True, None),),
    )
    deps.read.files[(2, "h1")] = "| 항목 | 결과 |\n|---|---|\n| cispr25 방사성방출(re) | 통과 |"
    ledger = Ledger()
    text = executor(deps, ledger).execute(
        tool("grep", pattern=r"CISPR\s*25 방사성\s*방출\(RE\)", ignore_case=True)
    )
    assert "[1] " in text and "CISPR 25 방사성 방출(RE) 시험은 통과했습니다." in text
    assert "[2] " in text and "파일: 결과표.xlsx" in text
    first, second = ledger.get(1), ledger.get(2)
    assert (first.kind, first.mail_id, first.part) == ("passage", 2, "mail_body")
    assert (second.owner_kind, second.part, second.blob_hash) == ("attachment", "attachment_text", "h1")
    assert second.table_header == "| 항목 | 결과 |"
    step = executor(deps, Ledger())
    step.execute(tool("grep", pattern="cispr", ignore_case=True, mail_ids=[2]))
    assert step.steps[-1]["conditions"] == {
        "pattern": "cispr",
        "ignore_case": True,
        "mail_ids": [2],
        "matches": 2,
    }
    draft = parse_draft("RE 시험은 통과했습니다. [1]", known=ledger.numbers)
    assert compose(draft, ledger).citations[0].excerpts[0].text == first.text


def test_grep_never_returns_excluded_mail_and_respects_mail_ids():
    deps = setup()
    deps.read.mails[2] = MailText(row(2), (), BODY, ())
    # 대상이 아닌 메일(읽기 포트에 없음)은 번호를 줘도 나오지 않는다.
    ledger = Ledger()
    text = executor(deps, ledger).execute(tool("grep", pattern="11월 20일", mail_ids=[1, 99]))
    assert {ledger.get(n).mail_id for n in ledger.numbers} == {1}
    assert "외" not in text
    none = executor(deps).execute(tool("grep", pattern="없는 글자"))
    assert "맞는 줄 없음" in none


def test_grep_caps_lines_and_reports_remainder():
    deps = setup()
    deps.read.mails = {
        i: MailText(row(i), (), "\n".join(f"부품 번호 PN-{i}-{k} 확인" for k in range(3)), ())
        for i in range(1, 21)
    }
    ledger = Ledger()
    text = executor(deps, ledger).execute(tool("grep", pattern="부품 번호"))
    assert len(text) <= TOOL_RESULT_CHARS
    shown = len(ledger.numbers)
    assert shown == 8 and f"외 {60 - shown}건" in text
    assert _labels(text) == sorted(ledger.numbers)
    rest = text.split("그 밖에 맞은 메일", 1)[1]
    assert rest.count("(3줄)") == 10 and "외 7통" in rest


def _labels(text):
    import re

    return [int(n) for label in re.findall(r"^\[([\d,]+)\]", text, re.M) for n in label.split(",")]


def test_grep_registers_only_lines_it_shows():
    deps = setup()
    deps.read.mails = {i: MailText(row(i), (), f"부품 번호 {i} " + "가" * 280, ()) for i in range(1, 21)}
    ledger = Ledger()
    text = executor(deps, ledger).execute(tool("grep", pattern="부품 번호"))
    assert len(text) <= TOOL_RESULT_CHARS
    assert ledger.numbers and _labels(text) == sorted(ledger.numbers)
    assert "그 밖에 맞은 메일" in text


def test_plan_echoes_and_replaces_without_evidence():
    deps = setup()
    ledger = Ledger()
    run = executor(deps, ledger)
    run.execute(tool("plan", items=[{"text": "납품일", "done": False}, {"text": "검수일", "done": False}]))
    text = run.execute(tool("plan", items=[{"text": "납품일", "done": True}]))
    assert "1. ☑ 납품일" in text and "검수일" not in text
    assert run.plan == (("납품일", True),) and not ledger.numbers


def test_calculate_registers_citable_calculation_with_sources():
    deps = setup()
    ledger = Ledger()
    run = executor(deps, ledger)
    run.execute(tool("list_mails"))
    text = run.execute(tool("calculate", expression="1,800,000 * 0.9", sources=[2]))
    n = max(ledger.numbers)
    assert f"[{n}] 계산: 1,800,000 * 0.9 = 1,620,000 (입력 근거 [2])" in text
    calc = ledger.get(n)
    assert (calc.kind, calc.sources, calc.text) == ("calculation", (2,), "1,800,000 * 0.9 = 1,620,000")
    answer = compose(parse_draft("할인가는 1,620,000원입니다. [3]", known=ledger.numbers), ledger)
    cited = {c.number: c for c in answer.citations}
    calc_citation = next(c for c in answer.citations if c.query.get("tool") == "calculate")
    assert calc_citation.kind == "query"
    assert calc_citation.query["result"] == "1,620,000"
    assert [cited[s].mail_id for s in calc_citation.query["sources"]] == [1]
    assert 1 in answer.mail_ids


def test_calculation_citation_is_saved_as_query(qa_store):
    from mailmgr.features.qa import store as qa

    from .conftest import add_mail

    add_mail(qa_store.writer, 1, body=BODY)
    ledger = Ledger()
    source = ledger.add_passage(1, BODY, "납품은 11월 20일로 확정되었습니다.", header={"mail_id": 1})
    ledger.add_calculation('date("2026-11-20") + days(7)', "2026-11-27(금)", [source])
    answer = compose(parse_draft("검수 마감은 11월 27일입니다. [2]", known=ledger.numbers), ledger)
    _, tid = qa.create_turn(qa_store.writer, "검수 마감은?")
    qa.finish_turn(qa_store.writer, tid, answer)
    saved = qa.get_turn(qa_store.writer, tid)
    assert saved is not None
    by_kind = {c["number"]: c for c in saved["citations"]}
    calc = next(c for c in by_kind.values() if c["query"] and c["query"].get("tool") == "calculate")
    assert calc["kind"] == "query" and calc["mail_id"] is None
    assert calc["query"]["expression"] == 'date("2026-11-20") + days(7)'
    assert [by_kind[n]["mail_id"] for n in calc["query"]["sources"]] == [1]


def test_calculate_requires_known_sources_except_date_arithmetic():
    deps = setup()
    ledger = Ledger()
    run = executor(deps, ledger)
    assert "장부에 없는" in run.execute(tool("calculate", expression="1 + 1", sources=[5]))
    assert "sources에 넣으세요" in run.execute(tool("calculate", expression="1 + 1", sources=[]))
    assert "계산하지 않음" in run.execute(
        tool("calculate", expression="date('2026-06-09') + __import__('os')", sources=[])
    )
    assert not ledger.numbers
    text = run.execute(
        tool("calculate", expression='next_weekday(date("2026-06-09"), "목", weeks_ahead=1)', sources=[])
    )
    assert "= 2026-06-18(목)" in text and ledger.get(1).sources == ()
    assert json.dumps(run.steps[-1]["conditions"], ensure_ascii=False).count("next_weekday") == 1


def _pn_deps():
    deps = setup()
    deps.read.mails = {
        i: MailText(row(i), (), "\n".join(f"부품 번호 PN-{i}-{k} 확인" for k in range(3)), ())
        for i in range(1, 4)
    }
    return deps


@pytest.mark.parametrize(
    "flag,label,count",
    [
        ("count", "맞은 줄 9개, 메일 3통", 9),
        ("files_with_matches", "맞은 메일 3통", 3),
        ("only_matching", "맞은 글 9개", 9),
    ],
)
def test_grep_count_list_and_only_matching_are_one_query_evidence(flag, label, count):
    deps = _pn_deps()
    ledger = Ledger()
    text = executor(deps, ledger).execute(tool("grep", pattern=r"PN-\d+-\d+", **{flag: True}))
    (n,) = ledger.numbers
    evidence = ledger.get(n)
    assert evidence.kind == "query" and evidence.tool == "grep" and evidence.count == count
    assert label in evidence.label and f"조회 조건 [{n}]: " in text
    assert len(evidence.conditions["results"]) == (9 if flag == "only_matching" else 3)
    if flag == "only_matching":
        assert "메일 3: PN-3-0" in text


def test_grep_context_block_and_bad_regex():
    deps = _pn_deps()
    ledger = Ledger()
    text = executor(deps, ledger).execute(tool("grep", pattern="PN-2-1", before=1, after=1, mail_ids=[2]))
    assert "부품 번호 PN-2-0 확인\n부품 번호 PN-2-1 확인\n부품 번호 PN-2-2 확인" in text
    assert [ledger.get(n).text for n in ledger.numbers] == ["부품 번호 PN-2-1 확인"]
    assert "정규식 오류" in executor(deps).execute(tool("grep", pattern="("))


def test_grep_scope_and_filters_reach_read_port():
    deps = _pn_deps()
    executor(deps).execute(tool("grep", pattern="PN", sender="kim", date_from="2026-11-01", **{"in": "body"}))
    query, mail_ids, scope = deps.read.grep_target_calls[-1]
    assert (query.sender, query.date_from, mail_ids, scope) == ("kim", "2026-11-01", None, "body")


def test_sql_search_registers_rows_as_one_query_evidence():
    from mailmgr.features.qa.ports import SqlResult

    deps = setup()
    deps.read.sql_result = SqlResult(("sender_name", "n"), (("박지훈", 3), ("이수연", 2)), 2)
    ledger = Ledger()
    text = executor(deps, ledger).execute(
        tool("sql_search", sql="select sender_name, count(*) n from mails group by 1")
    )
    (n,) = ledger.numbers
    evidence = ledger.get(n)
    assert (evidence.kind, evidence.tool, evidence.count) == ("query", "sql_search", 2)
    assert evidence.conditions["rows"] == [["박지훈", 3], ["이수연", 2]]
    assert f"조회 조건 [{n}]: 질의 결과 2행" in text and "박지훈 | 3" in text
    deps.read.sql_result = SqlResult(error="mails·recipients·attachments 뷰만 SELECT로 볼 수 있습니다")
    ledger = Ledger()
    assert "뷰만" in executor(deps, ledger).execute(tool("sql_search", sql="select * from mail"))
    assert not ledger.numbers


def test_explore_step_keeps_reader_trace():
    deps = setup(
        tool("sh", command="cat mails/2026-11/m-000001.md"),
        tool("report", quotes=[{"source": 2, "quote": BODY}], note=""),
    )
    step = executor(deps)
    step.execute(tool("explore", task="납품일", mail_ids=[1]))
    reader = step.steps[-1]["reader"]
    assert reader["end"] == "report" and reader["tools"][0]["tool"] == "sh"
    assert reader["tools"][0]["args"]["commands"] == ["cat"]
