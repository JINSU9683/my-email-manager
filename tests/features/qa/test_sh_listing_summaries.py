"""가상 셸 목록(find·ls -l·grep -l)의 메일·스레드 요약 표시와 길이 단계 축소를 확인한다."""

import json
from dataclasses import replace

from langchain_core.messages import ToolMessage

from mailmgr.core.llm.defaults import package_prompt
from mailmgr.features.qa import explore as explore_agent
from mailmgr.features.qa.domain.ledger import Ledger
from mailmgr.features.qa.domain.limits import Budget
from mailmgr.features.qa.domain.okf import OkfName
from mailmgr.features.qa.ports import FileRef, MailText, ThreadCard
from mailmgr.features.qa.shell_run import PAGE_CHARS, SUMMARY_CUTS
from mailmgr.features.qa.tools import TOOL_RESULT_CHARS

from .fakes import BODY, row, setup, tool
from .test_agent_tools import executor


def _sh(command: str):
    return tool("sh", command=command)


def _explore(deps, ledger=None):
    return explore_agent.explore(
        "납품 일정을 확인해 주세요",
        deps=deps,
        ledger=ledger if ledger is not None else Ledger(),
        budget=Budget(),
        check_cancel=lambda: None,
    )


def _results(deps):
    return [
        json.loads(m.text.split("\n", 1)[1])
        for m in deps.llm.calls[-1][1]
        if isinstance(m, ToolMessage) and m.name == "sh"
    ]


def test_find_ls_l_grep_l_show_mail_summary_and_omit_when_absent():
    summary1 = "일정이 다음 주 화요일로 확정되었습니다."
    deps = setup(
        _sh("find mails -type f"),
        _sh("ls -l mails/2026-11/"),
        _sh("ls mails/2026-11/"),
        _sh("ls -l threads/t-000001/"),
        _sh("grep -l '검수' mails"),
        tool("report", quotes=[], note=""),
    )
    deps.read.mails[1] = MailText(
        replace(row(1), summary=summary1),
        (("to", "나", "me@x"),),
        BODY,
        (FileRef("att1", 7, "규격서.pdf", "attachment", True, None),),
    )
    deps.read.files[(1, "att1")] = "첨부 검수 기준서"
    deps.read.mails[2] = MailText(replace(row(2), summary=None), (("to", "나", "me@x"),), BODY, ())
    _explore(deps)
    found, ls_l, ls_plain, thread_ls, grep_l = _results(deps)

    expected_m1 = f"mails/2026-11/m-000001.md  납품 일정 1 요약(안내용): {summary1}"
    expected_m2 = "mails/2026-11/m-000002.md  납품 일정 2"
    expected_att = "mails/2026-11/m-000001.a1.md  규격서.pdf"

    assert set(found["output"].splitlines()) == {expected_m1, expected_m2, expected_att}
    assert set(ls_l["output"].splitlines()) == {expected_m1, expected_m2, expected_att}
    assert "요약(안내용):" not in ls_plain["output"]
    assert "납품 일정" not in ls_plain["output"]
    assert thread_ls["output"].splitlines() == [
        f"threads/t-000001/01-m-000001.md  납품 일정 1 요약(안내용): {summary1}",
        "threads/t-000001/02-m-000002.md  납품 일정 2",
    ]
    assert set(grep_l["output"].splitlines()) == {expected_m1, expected_m2, expected_att}


def test_thread_path_shows_card_summary_when_present():
    deps = setup(
        _sh("find threads -name 't-*.md'"),
        _sh("ls -l threads"),
        _sh("grep -l '공통 스레드' threads"),
        tool("report", quotes=[], note=""),
    )
    deps.read.mails[2] = MailText(replace(row(2), thread_id=2, summary=None), (), BODY, ())
    deps.read.docs["threads/t-000001.md"] = "공통 스레드 1 본문"
    deps.read.docs["threads/t-000002.md"] = "공통 스레드 2 본문"
    deps.read.cards[1] = ThreadCard("스레드 1 카드 요약", (), (), 0)
    _explore(deps)
    found, ls_l, grep_l = _results(deps)

    expected_t1 = "threads/t-000001.md  납품 일정 1 요약(안내용): 스레드 1 카드 요약"
    expected_t2 = "threads/t-000002.md  납품 일정 2"
    assert set(found["output"].splitlines()) == {expected_t1, expected_t2}
    assert expected_t1 in ls_l["output"].splitlines()
    assert expected_t2 in ls_l["output"].splitlines()
    assert set(grep_l["output"].splitlines()) == {expected_t1, expected_t2}


def test_summary_cuts_step_down_300_100_0_on_output_limit():
    assert SUMMARY_CUTS == (300, 100, 0)
    long_summary = "요약" * 200  # 400자

    def make_deps(count: int, *commands: str):
        deps = setup(*(_sh(cmd) for cmd in commands), tool("report", quotes=[], note=""))
        deps.read.mails = {
            i: MailText(
                replace(row(i), date=f"2026-11-{(i % 28) + 1:02d}Z", summary=f"S{i:03d} " + long_summary),
                (),
                BODY,
                (),
            )
            for i in range(1, count + 1)
        }
        return deps

    # 1) 소수 메일(5통): 300자 요약으로 모두 표시
    deps_300 = make_deps(5, "find mails -type f")
    _explore(deps_300)
    (out_300,) = _results(deps_300)
    lines_300 = out_300["output"].splitlines()
    assert len(lines_300) == 5 and "note" not in out_300
    for line in lines_300:
        _, summary_part = line.split(" 요약(안내용): ", 1)
        assert len(summary_part) == 300

    # 2) 중간 메일(30통): 300자면 >6000자, 100자면 <=6000자 → 100자로 축소
    deps_100 = make_deps(30, "find mails -type f")
    _explore(deps_100)
    (out_100,) = _results(deps_100)
    lines_100 = out_100["output"].splitlines()
    assert len(lines_100) == 30 and len(out_100["output"]) <= PAGE_CHARS and "note" not in out_100
    for line in lines_100:
        _, summary_part = line.split(" 요약(안내용): ", 1)
        assert len(summary_part) == 100

    # 3) 다수 메일(80통): 100자도 >6000자, 0자면 <=6000자 → 요약 생략(제목만), 파이프 | head -n 3은 300자 유지
    deps_0 = make_deps(80, "find mails -type f", "find mails -type f | head -n 3")
    _explore(deps_0)
    out_0, out_head = _results(deps_0)
    lines_0 = out_0["output"].splitlines()
    assert len(lines_0) == 80 and len(out_0["output"]) <= PAGE_CHARS and "note" not in out_0
    assert "요약(안내용):" not in out_0["output"]
    assert all("  납품 일정 " in line for line in lines_0)
    head_lines = out_head["output"].splitlines()
    assert len(head_lines) == 3
    for line in head_lines:
        _, summary_part = line.split(" 요약(안내용): ", 1)
        assert len(summary_part) == 300

    # 4) 메인 sh(3,000자 한도)에서도 300 → 100 → 0 단계 축소
    deps_main = make_deps(15)
    ledger = Ledger()
    text = executor(deps_main, ledger).execute(_sh("find mails -type f"))
    assert len(text) <= TOOL_RESULT_CHARS
    body_lines = text.splitlines()[2:]  # 배너, 조회 조건 [1] 제외
    assert len(body_lines) == 15
    for line in body_lines:
        _, summary_part = line.split(" 요약(안내용): ", 1)
        assert len(summary_part) == 100


def test_grep_content_lines_and_cat_sed_are_unchanged_without_summary():
    marker = "요약전용표시문구"
    path = "mails/2026-11/m-000001.md"
    deps = setup(
        _sh(f"grep '검수' {path}"),
        _sh(f"cat {path}"),
        _sh(f"sed -n '1,8p' {path}"),
        tool("report", quotes=[{"source": 1, "quote": BODY}], note="확인"),
    )
    deps.read.mails[1] = MailText(replace(row(1), summary=marker), (("to", "나", "me@x"),), BODY, ())
    ledger = Ledger()
    result = _explore(deps, ledger)
    grep_out, cat_out, sed_out = _results(deps)

    assert grep_out["output"] == f"[원천 1] (본문) {path}:8: {BODY}"
    assert marker not in grep_out["output"] and "요약(안내용)" not in grep_out["output"]
    assert marker not in cat_out["output"] and "요약(안내용)" not in cat_out["output"]
    assert marker not in sed_out["output"] and "요약(안내용)" not in sed_out["output"]
    assert f"[원천 3] (본문) {path}:8: {BODY}" in cat_out["output"]
    assert result.evidence == (1,) and ledger.get(1).text == BODY


def test_listing_lines_have_no_citation_source_in_explore_or_main():
    summary = "요약은 근거가 아니므로 인용할 수 없습니다."
    deps = setup(
        _sh("find mails -type f"),
        _sh("ls -l mails/2026-11"),
        _sh("grep -l '검수' mails"),
        tool("report", quotes=[{"source": 1, "quote": summary}], note=""),
        tool("report", quotes=[], note=""),
    )
    deps.read.mails[1] = MailText(replace(row(1), summary=summary), (("to", "나", "me@x"),), BODY, ())
    ledger = Ledger()
    result = _explore(deps, ledger)
    assert result.evidence == () and not ledger.numbers
    assert all(not t["sources"] for t in result.trace["tools"])
    for payload in _results(deps):
        assert "[원천" not in payload["output"]
        assert f"요약(안내용): {summary}" in payload["output"]

    # 메인 sh에서도 목록은 원문 passage 근거가 아니라 조회 조건 하나다.
    deps_main = setup()
    deps_main.read.mails[1] = MailText(replace(row(1), summary=summary), (("to", "나", "me@x"),), BODY, ())
    main_ledger = Ledger()
    text = executor(deps_main, main_ledger).execute(_sh("find mails -type f"))
    assert f"요약(안내용): {summary}" in text
    (n,) = main_ledger.numbers
    assert main_ledger.get(n).kind == "query"


def test_multiline_summary_is_collapsed_to_single_line():
    deps = setup(_sh("find mails -type f"), tool("report", quotes=[], note=""))
    deps.read.names = [
        OkfName(
            "mails/2026-11/m-000001.md", "mail", "납품 일정", "2026-11-01Z", 1, None, "첫 줄\n  둘째 줄\t끝"
        )
    ]
    _explore(deps)
    (out,) = _results(deps)
    assert out["output"] == "mails/2026-11/m-000001.md  납품 일정 요약(안내용): 첫 줄 둘째 줄 끝"


def test_explore_prompt_marks_listing_summary_as_guidance_not_evidence():
    prompt = package_prompt("qa_explore")
    assert "요약" in prompt and "안내용" in prompt and "근거가 아니다" in prompt
