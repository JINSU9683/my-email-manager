import pytest

from mailmgr.features.qa import inquiry
from mailmgr.features.qa.domain.ledger import Ledger
from mailmgr.features.qa.domain.limits import Budget
from mailmgr.features.qa.ports import Identity

from .fakes import LOCAL_DISABLED, candidates, local_deps, setup


def run(deps, budget=None, **kwargs):
    return inquiry.unreplied(
        deps=deps, ledger=Ledger(), budget=budget or Budget(), check_cancel=lambda: None, **kwargs
    )


def test_only_inquiries_latest_first_with_limit():
    deps = setup(
        {"mails": [{"n": 1, "inquiry": True}, {"n": 2, "inquiry": False}, {"n": 3, "inquiry": True}]}
    )
    candidates(deps.read, 3)
    result = run(deps, limit=1)
    assert [r.mail_id for r in result.rows] == [3]
    assert result.evidence and result.notices == ()


def test_inquiry_input_shows_mail_dates_in_local_time():
    from dataclasses import replace
    from datetime import datetime

    deps = setup({"mails": [{"n": 1, "inquiry": True}]})
    candidates(deps.read, 1)
    deps.read.candidates = [
        replace(c, row=replace(c.row, date="2026-09-02T23:50:32Z")) for c in deps.read.candidates
    ]
    run(deps)
    local = datetime.fromisoformat("2026-09-02T23:50:32+00:00").astimezone().strftime("%Y-%m-%d %H:%M")
    sent = deps.llm.calls[-1][1][0].text
    assert local in sent and "23:50:32Z" not in sent


def test_batches_of_ten_and_missing_is_not_inquiry():
    deps = setup({"mails": [{"n": 1, "inquiry": True}]}, {"mails": [{"n": 11, "inquiry": True}]})
    candidates(deps.read, 11)
    result = run(deps)
    assert [r.mail_id for r in result.rows] == [11, 1]
    assert len(deps.llm.calls) == 2
    assert deps.read.candidate_calls == [(30, 60)]


def test_time_budget_returns_partial_notice():
    now = [0.0]
    deps = setup({"mails": [{"n": 1, "inquiry": True}]}, after_call=lambda: now.__setitem__(0, 95))
    candidates(deps.read, 11)
    result = run(deps, Budget(time_limit_s=90, clock=lambda: now[0]))
    assert [r.mail_id for r in result.rows] == [11]
    assert result.notices == ("inquiry_partial",)


def test_no_identity_returns_notice_without_llm_call():
    deps = setup()
    deps.read.owner = Identity((), ())
    result = run(deps)
    assert result.rows == () and result.notices == ("no_identity",)
    assert deps.llm.calls == [] and deps.read.candidate_calls == []


def test_long_bodies_are_split_into_context_sized_batches():
    from dataclasses import replace

    deps = setup(*[{"mails": [{"n": n, "inquiry": True} for n in range(1, 12)]}] * 11, input_chars=4000)
    candidates(deps.read, 11)
    deps.read.candidates = [replace(c, body="문의 내용" * 1000) for c in deps.read.candidates]
    assert len(run(deps).rows) == 11
    assert all(len(c[1][0].text) + 500 <= 4000 for c in deps.llm.calls)


def test_days_and_limit_are_capped_and_query_matches_rows():
    deps = setup({"mails": [{"n": n, "inquiry": True} for n in range(1, 11)]})
    candidates(deps.read, 10)
    ledger = Ledger()
    result = inquiry.unreplied(
        deps=deps, ledger=ledger, budget=Budget(), check_cancel=lambda: None, days=999, limit=999
    )
    assert deps.read.candidate_calls == [(365, 60)]
    assert ledger.get(result.evidence[0]).count == 10
    assert ledger.get(result.evidence[0]).mail_ids == tuple(range(10, 0, -1))


@pytest.mark.skipif(LOCAL_DISABLED, reason="로컬 LLM 옵트인")
def test_local_inquiry_separates_question_from_notice(tmp_path):
    from dataclasses import replace

    deps = local_deps(tmp_path)
    candidates(deps.read, 2)
    deps.read.candidates[0] = replace(
        deps.read.candidates[0], body="납품 가능한 날짜를 내일까지 답장해 주시겠습니까?"
    )
    deps.read.candidates[1] = replace(
        deps.read.candidates[1], body="회의 자료 공유합니다. 확인 및 회신 불필요합니다."
    )
    result = run(deps, Budget(time_limit_s=180))
    assert [r.mail_id for r in result.rows] == [1]


@pytest.mark.parametrize("failure", ["failed", "invalid"])
def test_failed_batch_is_counted_as_unchecked(failure):
    from mailmgr.core.llm.gateway import LlmResult
    from mailmgr.features.qa.tools import Executor

    from .fakes import tool

    def responses():
        bad = (
            LlmResult("", 1, "fake", "fake", status="failed")
            if failure == "failed"
            else LlmResult("형식 오류", 1, "fake", "fake")
        )
        return bad, {"mails": [{"n": 11, "inquiry": True}]}

    deps = setup(*responses())
    candidates(deps.read, 11)
    result = run(deps)
    assert len(result.rows) == 1 and result.unchecked == 10

    deps = setup(*responses())
    candidates(deps.read, 11)
    text = Executor(deps, Ledger(), Budget(), lambda: None).execute(tool("list_unreplied"))
    assert (
        "주의: 후보 10통은 문의 판정 모델의 응답을 받지 못해 확인하지 못했습니다. "
        "목록이 전부가 아닐 수 있습니다(빠진 메일이 문의가 아닌 것이 아님)"
    ) in text


def test_all_batches_judged_leave_nothing_unchecked():
    deps = setup({"mails": [{"n": 1, "inquiry": True}]})
    candidates(deps.read, 3)
    assert run(deps).unchecked == 0
