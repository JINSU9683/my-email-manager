"""목록 대조(check_coverage_list, 2026-12-14): 잘린 목록에서 본 메일만으로 답하면 한 번 되돌린다."""

from langchain_core.messages import HumanMessage

from mailmgr.features.qa.domain.limits import Budget
from mailmgr.features.qa.graph import run
from mailmgr.features.qa.ports import MailText

from .fakes import covered, row, setup, tool

NOTICE = "통만 봤습니다"


def _mails(deps, count):
    deps.read.mails = {i: MailText(row(i), (), "", ()) for i in range(1, count + 1)}


def _back(deps):
    return [
        m.text
        for _, ms, _, _ in deps.llm.calls
        for m in ms
        if isinstance(m, HumanMessage) and NOTICE in m.text
    ]


def _checks(result):
    return [s for s in result.process["steps"] if s["tool"] == "check_coverage_list"]


ANSWER = "해당 메일은 두 통입니다. [2][3]"
VERIFIED = {"units": [{"n": 1, "supported": True}]}


def test_answer_citing_a_cut_list_is_sent_back_once():
    deps = setup(
        tool("list_mails", sender="kim"),
        tool("submit_answer", answer=ANSWER, not_found=[]),
        tool("submit_answer", answer=ANSWER, not_found=[]),
        covered(),
        VERIFIED,
    )
    _mails(deps, 25)
    events, records = [], []
    result = run("김 님이 보낸 메일은?", deps=deps, event=events.append, trace=records.append)
    assert result.answer.outcome == "answered" and result.main_calls == 3
    (back,) = _back(deps)
    assert "조회 [1]: 전체 25통 중 20통만 봤습니다(다음 쪽 offset 20)" in back
    assert "고른 기준" in back and "이전에 제출한 답:" in back
    assert _checks(result) == [
        {"tool": "check_coverage_list", "lists": 1, "short": 1, "sent_back": True, "seconds": 0}
    ]
    drafts = [e for e in events if e.get("type") == "draft" and e.get("outcome") == "coverage_list"]
    assert len(drafts) == 1 and drafts[0]["missing"] == ["조회 [1] 전체 25통 중 20통"]
    # 상세 기록에도 별도 종류로 남아 셀 수 있다.
    checks = [r for r in records if r.get("kind") == "check" and r.get("name") == "coverage_list"]
    assert [r["phase"] for r in checks] == ["start", "end"] and checks[-1]["sent_back"] is True


def test_reading_every_page_means_no_send_back():
    deps = setup(
        tool("list_mails", sender="kim"),
        tool("list_mails", sender="kim", offset=20),
        tool("submit_answer", answer=ANSWER, not_found=[]),
        covered(),
        VERIFIED,
    )
    _mails(deps, 25)
    result = run("김 님이 보낸 메일은?", deps=deps)
    assert result.answer.outcome == "answered" and not _back(deps)
    assert _checks(result) == []


def test_whole_list_seen_means_no_check():
    deps = setup(
        tool("list_mails", sender="kim"),
        tool("submit_answer", answer=ANSWER, not_found=[]),
        covered(),
        VERIFIED,
    )
    _mails(deps, 5)
    result = run("김 님이 보낸 메일은?", deps=deps)
    assert not _back(deps) and _checks(result) == []


def test_citing_one_mail_from_a_cut_list_is_not_sent_back():
    deps = setup(
        tool("list_mails", sender="kim"),
        tool("submit_answer", answer="가장 최근 메일입니다. [2]", not_found=[]),
        covered(),
        VERIFIED,
    )
    _mails(deps, 25)
    result = run("김 님이 마지막으로 보낸 메일은?", deps=deps)
    assert not _back(deps)
    assert _checks(result) == [
        {"tool": "check_coverage_list", "lists": 1, "short": 0, "sent_back": False, "seconds": 0}
    ]


def test_citing_only_the_query_itself_is_not_sent_back():
    # 전체 수만 답하는 질문은 조회 근거를 인용하며 목록의 메일을 고르지 않는다.
    deps = setup(
        tool("list_mails", sender="kim"),
        tool("submit_answer", answer="모두 25통입니다. [1]", not_found=[]),
        covered(),
        VERIFIED,
    )
    _mails(deps, 25)
    result = run("김 님이 보낸 메일은 몇 통?", deps=deps)
    assert not _back(deps) and not any(c["sent_back"] for c in _checks(result))


def test_skipped_on_last_call():
    deps = setup(
        tool("list_mails", sender="kim"),
        tool("submit_answer", answer=ANSWER, not_found=[]),
        VERIFIED,
    )
    _mails(deps, 25)
    result = run("김 님이 보낸 메일은?", deps=deps, budget=Budget(max_calls=2))
    assert result.answer.outcome == "answered" and not _back(deps) and _checks(result) == []


def test_skipped_when_time_is_short():
    clock = [0.0]
    deps = setup(
        tool("list_mails", sender="kim"),
        tool("submit_answer", answer=ANSWER, not_found=[]),
        VERIFIED,
        after_call=lambda: clock.__setitem__(0, clock[0] + 35),
    )
    _mails(deps, 25)
    result = run("김 님이 보낸 메일은?", deps=deps, budget=Budget(time_limit_s=90, clock=lambda: clock[0]))
    assert result.answer.outcome == "answered" and not _back(deps) and _checks(result) == []
