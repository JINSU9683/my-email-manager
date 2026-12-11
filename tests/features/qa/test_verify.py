import json

import pytest

from mailmgr.core.llm.gateway import LlmResult, LlmUnavailable
from mailmgr.core.llm.rate_limit import RateLimited
from mailmgr.features.qa import verify
from mailmgr.features.qa.domain.answer import compose, parse_draft
from mailmgr.features.qa.domain.ledger import Ledger
from mailmgr.features.qa.domain.limits import Budget

from .fakes import BODY, LOCAL_DISABLED, local_deps, setup


def check(deps, text, ledger):
    return verify.verify(
        parse_draft(text, known=ledger.numbers),
        deps=deps,
        ledger=ledger,
        budget=Budget(),
        check_cancel=lambda: None,
    )


def test_supported_kept_unsupported_removed():
    ledger = Ledger()
    ledger.add_passage(1, BODY, BODY)
    text = "납품일은 20일입니다. [1] 납품일은 21일입니다. [1]"
    keep = check(setup({"units": [{"n": 1, "supported": True}, {"n": 2, "supported": False}]}), text, ledger)
    answer = compose(parse_draft(text, known=ledger.numbers), ledger, keep=keep)
    assert keep == (0,) and "21일" not in answer.answer_md and answer.removed_count == 1


def test_unit_missing_in_reply_is_unsupported():
    ledger = Ledger()
    ledger.add_meta(1, {"subject": "제목"})
    assert check(setup({"units": []}), "제목 [1]", ledger) == ()


def test_count_sentences_are_judged_by_the_verify_model_with_the_total():
    # 수만 세기("메일 수" 근거)는 없어졌다. 목록 근거의 전체 수는 근거 확인 모델이 보고 판단한다.
    ledger = Ledger()
    ledger.add_query("list_mails", {}, 17, mail_ids=(1, 2), label="메일 목록")
    deps = setup({"units": [{"n": 1, "supported": False}]})
    assert check(deps, "총 7통 [1]", ledger) == ()
    assert '"count": 17' in deps.llm.calls[-1][1][0].text


def test_verify_input_shows_mail_dates_in_local_time():
    from datetime import datetime

    stamp = "2026-09-02T23:50:32Z"
    local = datetime.fromisoformat("2026-09-02T23:50:32+00:00").astimezone().strftime("%Y-%m-%d %H:%M")
    ledger = Ledger()
    ledger.add_passage(1, BODY, "납품은 11월 20일로 확정되었습니다.", header={"mail_id": 1, "date": stamp})
    deps = setup({"units": [{"n": 1, "supported": True}]})
    check(deps, "납품 [1]", ledger)
    sent = deps.llm.calls[-1][1][0].text
    assert local in sent and stamp not in sent


def test_mail_list_evidence_does_not_need_the_total_in_each_line():
    ledger = Ledger()
    ledger.add_query("list_mails", {}, 17, mail_ids=(1, 2), label="메일 목록")
    assert check(setup({"units": [{"n": 1, "supported": True}]}), "- 납품 일정 메일 [1]", ledger) == (0,)


def test_batches_of_twelve():
    ledger = Ledger()
    ledger.add_meta(1, {"subject": "제목"})
    deps = setup(
        {"units": [{"n": n, "supported": True} for n in range(1, 13)]},
        {"units": [{"n": 13, "supported": True}]},
    )
    assert check(deps, "\n".join(f"- 항목 {n} [1]" for n in range(13)), ledger) == tuple(range(13))
    assert len(deps.llm.calls) == 2 and all(c[0] == "qa_verify" for c in deps.llm.calls)


@pytest.mark.parametrize(
    "response",
    [
        LlmUnavailable("private error"),
        LlmResult("깨진 JSON", 1, "fake", "fake"),
        LlmResult("", 1, "fake", "fake", status="failed"),
    ],
)
def test_call_failure_raises_verify_failed(response):
    ledger = Ledger()
    ledger.add_meta(1, {})
    with pytest.raises(verify.VerifyFailed, match=r"^verify_failed$"):
        check(setup(response), "내용 [1]", ledger)


def test_meta_evidence_text_excludes_summary():
    ledger = Ledger()
    ledger.add_meta(1, {"subject": "제목", "summary": "가짜요약비밀"})
    deps = setup({"units": []})
    check(deps, "내용 [1]", ledger)
    assert "가짜요약비밀" not in str(deps.llm.calls)


def test_large_units_split_to_fit_context_without_dropping_evidence():
    ledger = Ledger()
    for n in range(3):
        ledger.add_passage(n + 1, "원" * 300, "원" * 300)
    deps = setup(*[{"units": [{"n": n, "supported": True} for n in range(1, 14)]}] * 13, input_chars=4000)
    text = "\n".join("- 주장 [1][2][3]" for _ in range(13))
    assert check(deps, text, ledger) == tuple(range(13))
    assert all(len(c[1][0].text) + 500 <= 4000 for c in deps.llm.calls)


def test_single_oversized_unit_fails_without_unverified_answer():
    ledger = Ledger()
    ledger.add_meta(1, {"subject": "원" * 5000})
    deps = setup({"units": [{"n": 1, "supported": True}]}, input_chars=1000)
    with pytest.raises(verify.VerifyFailed):
        check(deps, "주장 [1]", ledger)
    assert deps.llm.calls == []


def test_chunk_verification_shares_text_and_splits_on_budget():
    ledger = Ledger()
    first = "a" * 2400
    second = "b" * 2400
    ledger.add_chunk(1, first, header={"subject": "Schedule"})
    ledger.add_chunk(2, second, header={"subject": "Approval"})
    deps = setup(
        {"units": [{"n": 1, "supported": True}, {"n": 2, "supported": True}]},
        {"units": [{"n": 3, "supported": True}]},
        input_chars=4000,
    )
    assert check(deps, "First [1]\nSecond [1]\nThird [2]", ledger) == (0, 1, 2)
    messages = [call[1][0].text for call in deps.llm.calls]
    assert len(messages) == 2
    assert messages[0].count(first) == 1 and messages[1].count(second) == 1
    assert all(len(message) + 500 <= 4000 for message in messages)
    payload = json.loads(messages[0].rsplit("\n", 1)[1])
    assert payload["chunks"] == [{"n": 1, "kind": "chunk", "header": {"subject": "Schedule"}, "text": first}]
    assert [unit["evidence"] for unit in payload["units"]] == [[{"chunk": 1}], [{"chunk": 1}]]


def test_chunks_fit_the_budget_after_a_long_configured_verification_prompt():
    ledger = Ledger()
    ledger.add_chunk(1, "a" * 1700, header={})
    ledger.add_chunk(2, "b" * 1700, header={})
    deps = setup({"units": [{"n": 1, "supported": True}]}, {"units": [{"n": 2, "supported": True}]})
    deps.llm.input_chars = lambda stage, *, body_only=False: 3200 if body_only else 4500
    assert check(deps, "First [1]\nSecond [2]", ledger) == (0, 1)
    assert all(len(call[1][0].text) <= 3200 for call in deps.llm.calls)


def test_verification_uses_grace_and_cancellation_propagates():
    ledger = Ledger()
    ledger.add_meta(1, {})
    now = [0.0]
    budget = Budget(time_limit_s=1, clock=lambda: now[0])
    now[0] = 2
    deps = setup({"units": [{"n": 1, "supported": True}]})
    assert verify.verify(
        parse_draft("주장 [1]", known={1}), deps=deps, ledger=ledger, budget=budget, check_cancel=lambda: None
    ) == (0,)
    assert deps.llm.calls[0][3] == 59
    with pytest.raises(InterruptedError):
        verify.verify(
            parse_draft("주장 [1]", known={1}),
            deps=deps,
            ledger=ledger,
            budget=budget,
            check_cancel=lambda: (_ for _ in ()).throw(InterruptedError()),
        )


@pytest.mark.skipif(LOCAL_DISABLED, reason="로컬 LLM 옵트인")
def test_local_verify_rejects_contradiction(tmp_path):
    ledger = Ledger()
    ledger.add_passage(1, BODY, BODY)
    draft = parse_draft("납품은 11월 21일로 확정되었습니다. [1]", known={1})
    assert (
        verify.verify(
            draft,
            deps=local_deps(tmp_path),
            ledger=ledger,
            budget=Budget(time_limit_s=180),
            check_cancel=lambda: None,
        )
        == ()
    )


def test_verify_input_carries_table_header_and_file_name():
    from dataclasses import replace

    from mailmgr.features.qa.ports import FileRef

    table = "| 항목 | 이전 기준 | 새 기준 |\n|---|---|---|\n| 점심 한도 | 10,000원 | 20,000원 |"
    deps = setup({"units": [{"n": 1, "supported": True}]})
    mail = deps.read.mails[1]
    deps.read.mails[1] = replace(mail, files=(FileRef("h1", 3, "기준표.xlsx", "attachment", True, None),))
    ledger = Ledger()
    ledger.add_passage(
        1, table, "| 점심 한도 | 10,000원 | 20,000원 |", owner_kind="attachment", blob_hash="h1"
    )
    check(deps, "새 기준의 점심 한도는 20,000원입니다. [1]", ledger)
    sent = deps.llm.calls[0][1][-1].content
    assert '"table_header": "| 항목 | 이전 기준 | 새 기준 |"' in sent
    assert '"file": "기준표.xlsx"' in sent


def test_verify_input_marks_image_answer_with_question():
    from dataclasses import replace

    from mailmgr.features.qa.ports import FileRef

    deps = setup({"units": [{"n": 1, "supported": True}]})
    mail = deps.read.mails[1]
    deps.read.mails[1] = replace(mail, files=(FileRef("h1", 3, "그래프.png", "image", True, None),))
    ledger = Ledger()
    n = ledger.add_image_answer(1, "h1", "가장 높은 막대는 빨간색이다.", question="가장 높은 막대의 색은?")
    assert n == 1
    assert check(deps, "가장 높은 막대는 빨간색입니다. [1]", ledger) == (0,)
    sent = json.loads(deps.llm.calls[0][1][-1].content.split("\n", 1)[1])
    evidence = sent["units"][0]["evidence"][0]
    assert evidence["kind"] == "image_answer"
    assert evidence["question"] == "가장 높은 막대의 색은?"
    assert evidence["text"] == "가장 높은 막대는 빨간색이다."
    assert evidence["file"] == "그래프.png"


def test_verify_input_has_calculation_with_sources():
    deps = setup({"units": [{"n": 1, "supported": True}]})
    ledger = Ledger()
    source = ledger.add_passage(1, BODY, "납품은 11월 20일로 확정되었습니다.", header={"mail_id": 1})
    assert source == 1
    calc = ledger.add_calculation('date("2026-11-20") + days(7)', "2026-11-27(금)", [source])
    assert check(deps, "검수는 11월 27일까지입니다. [2]", ledger) == (0,)
    sent = json.loads(deps.llm.calls[0][1][-1].content.split("\n", 1)[1])
    (evidence,) = sent["units"][0]["evidence"]
    assert evidence == {
        "kind": "calculation",
        "expression": 'date("2026-11-20") + days(7)',
        "result": "2026-11-27(금)",
        "sources": [
            {
                "n": 1,
                "kind": "passage",
                "header": {"mail_id": 1},
                "text": "납품은 11월 20일로 확정되었습니다.",
            }
        ],
    }
    assert ledger.get(calc).kind == "calculation"
    with pytest.raises(KeyError):
        ledger.add_calculation("1 + 1", "2", [99])


@pytest.mark.parametrize(
    "response,reason",
    [
        (LlmUnavailable("private error"), "connection"),
        (RateLimited("private"), "connection"),
        (TimeoutError("timeout"), "timeout"),
        (LlmResult("깨진 JSON", 1, "fake", "fake"), "model_failed"),
        (LlmResult("", 1, "fake", "fake", status="failed"), "model_failed"),
        (RuntimeError("bug"), ""),
    ],
)
def test_call_failure_keeps_reason(response, reason):
    ledger = Ledger()
    ledger.add_meta(1, {})
    with pytest.raises(verify.VerifyFailed) as caught:
        check(setup(response), "내용 [1]", ledger)
    assert caught.value.reason == reason and str(caught.value) == "verify_failed"


def test_oversized_unit_reason_is_too_long():
    ledger = Ledger()
    ledger.add_meta(1, {"subject": "원" * 5000})
    with pytest.raises(verify.VerifyFailed) as caught:
        check(setup({"units": []}, input_chars=1000), "주장 [1]", ledger)
    assert caught.value.reason == "too_long"


def test_time_limit_reason_is_timeout():
    ledger = Ledger()
    ledger.add_meta(1, {})
    now = [0.0]
    budget = Budget(time_limit_s=10, clock=lambda: now[0])
    now[0] = 1000
    with pytest.raises(verify.VerifyFailed) as caught:
        verify.verify(
            parse_draft("내용 [1]", known=ledger.numbers),
            deps=setup(),
            ledger=ledger,
            budget=budget,
            check_cancel=lambda: None,
        )
    assert caught.value.reason == "timeout"
