import json
from contextlib import closing
from dataclasses import replace

import pytest

from mailmgr.features.qa import evaluation, store
from mailmgr.features.qa.domain.ledger import Ledger
from mailmgr.features.qa.domain.limits import Budget
from mailmgr.features.qa.graph import run
from mailmgr.features.qa.ports import Candidate, FileRef, MailText, SearchOutcome

from .fakes import covered, routed, row, setup, tool


def _submit(answer):
    return tool("submit_answer", answer=answer, not_found=[])


def _verified(*numbers):
    return {"units": [{"n": number, "supported": True} for number in numbers]}


def _steps(result):
    return [step for step in result.process["steps"] if step["tool"] == "attribute"]


def _main_requests(deps):
    return [request for stage, request, *_ in deps.llm.calls if stage == "qa_main"]


def test_unsourced_sentence_matched_and_kept_without_send_back():
    body = "충전시스템설계팀 3,100만 원으로 확정되었습니다."
    claim = "값은 3,100만 원입니다."
    deps = setup(
        tool("semantic_search", query="충전시스템설계팀"),
        {"quotes": [{"source": 1, "quote": body}]},
        _submit(claim),
        _verified(1),
        outcomes=[SearchOutcome((Candidate(row(), "mail", "mail_body", None, None, body),), False)],
    )
    deps.read.mails[1] = replace(deps.read.mails[1], body=body)
    result = run("금액은?", deps=deps)

    request = next(messages[-1].text for stage, messages, *_ in deps.llm.calls if stage == "qa_verify")
    [unit] = json.loads(request.split("\n", 1)[1])["units"]
    assert unit["text"] == claim and unit["evidence"][0]["text"] == result.ledger.get(1).text == body
    assert result.answer.removed_count == 0 and "[1](#cite-1" in result.answer.answer_md
    assert result.main_calls == len(_main_requests(deps)) == 2
    assert all(
        "아래 문장 끝에 근거 번호가 없어" not in msg.text for msgs in _main_requests(deps) for msg in msgs
    )
    [step] = _steps(result)
    assert step["ledger"] == step["verified"] == 1


def test_unmatched_sentence_dropped_without_send_back_when_units_remain():
    deps = setup(
        tool("list_mails"),
        _submit("한 통입니다. [1]\n\n근거 없는 ZX-99 사실."),
        _verified(1),
        covered(),
    )
    result = run("몇 통?", deps=deps)

    assert result.answer.removed_count == 1 and result.answer.outcome == "partial"
    assert "ZX-99" not in result.answer.answer_md and result.main_calls == 2
    [step] = _steps(result)
    assert step["unmatched"] == 1 and step["verified"] == 0


def test_all_unmatched_sends_back_once_with_unsourced_paragraph():
    deps = setup(
        tool("list_mails"),
        _submit("ZX-99 납품입니다."),
        _submit("납품입니다. [1]"),
        _verified(1),
    )
    events = []
    result = run("무엇을 납품했나요?", deps=deps, event=events.append)

    correction = _main_requests(deps)[2][-1].text
    assert "아래 문장 끝에 근거 번호가 없어" in correction
    assert "- ZX-99 납품입니다." in correction and "지금까지 받은 근거 번호: [1]" in correction
    assert "근거 확인에서 아래 단위를 뺐습니다" not in correction
    [retry] = [event for event in events if event.get("outcome") == "verify"]
    assert retry["unsourced_count"] == 1 and retry["removed_count"] == 0
    assert result.answer.removed_count == 0 and result.main_calls == 3


def test_absence_and_structure_lines_not_counted():
    deps = setup(
        tool("list_mails"),
        _submit("**요약**\n- 한 통입니다. [1]\n\n---\n\n첨부 내용은 메일에서 찾지 못했습니다."),
        _verified(1),
    )
    result = run("몇 통인가요?", deps=deps)

    assert result.answer.removed_count == 0 and result.answer.outcome == "answered"
    assert result.answer.answer_md.startswith("**요약**")
    [step] = _steps(result)
    assert step["structure"] == 2 and step["absence"] == 1


def test_previous_turn_observed_mail_line_becomes_evidence():
    deps = setup(_submit("B-02는 T-02 기준입니다."), _verified(1))
    deps.read.mails[9] = MailText(row(9), (), "B-02 일정은 T-02 기준으로 확정", ())
    result = run(
        "앞서 본 메일의 일정은?", deps=deps, ledger_state={"observed": [9]}, budget=Budget(max_calls=1)
    )

    assert [cite.mail_id for cite in result.answer.citations] == [9]
    [step] = _steps(result)
    assert step["mail"] == step["verified"] == 1
    assert deps.search.calls == []


def test_observed_attachment_becomes_passage_with_original_location():
    deps = setup(_submit("B-02는 T-02 기준입니다."), _verified(1))
    attachment = FileRef("report", 91, "시험표.xlsx", "attachment", True, None)
    deps.read.mails[9] = MailText(row(9), (), "첨부를 참고해주세요.", (attachment,))
    deps.read.files[9, "report"] = "B-02 일정은 T-02 기준으로 확정"
    result = run(
        "앞서 본 첨부의 일정은?", deps=deps, ledger_state={"observed": [9]}, budget=Budget(max_calls=1)
    )

    [cite] = result.answer.citations
    [excerpt] = cite.excerpts
    assert cite.mail_id == 9 and cite.header["file"] == "시험표.xlsx"
    assert (excerpt.owner_kind, excerpt.part, excerpt.attachment_id, excerpt.blob_hash) == (
        "attachment",
        "attachment_text",
        91,
        "report",
    )


def test_unseen_mail_is_not_a_candidate():
    deps = setup(_submit("B-02는 T-02 기준입니다."))
    deps.read.mails[9] = MailText(row(9), (), "B-02 일정은 T-02 기준으로 확정", ())
    result = run("앞서 본 메일의 일정은?", deps=deps, budget=Budget(max_calls=1))
    assert result.answer.citations == () and result.answer.removed_count == 1
    assert deps.search.calls == [] and _steps(result)[0]["unmatched"] == 1


def test_attributed_unit_still_requires_verification():
    deps = setup(
        tool("list_mails"),
        _submit("납품 일정입니다. [1]\n\n1번 문서입니다."),
        _verified(1),
    )
    result = run("어떤 일정인가요?", deps=deps)
    assert result.answer.removed_count == 1 and "문서입니다" not in result.answer.answer_md
    [step] = _steps(result)
    assert step["ledger"] == 1 and step["verified"] == 0


def test_removed_diagnostics_distinguish_attribution_layers_and_direct_citation(chat_db, tmp_path):
    ledger_claim = "1번 문서입니다."
    mail_claim = "B-02는 T-02 기준입니다."
    deps = setup(
        _submit(
            f"첨부 내용은 메일에서 찾지 못했습니다.\n\n{ledger_claim}\n\n{ledger_claim} [1] {mail_claim}\n\n"
            "메일 번호는 1입니다.\n\nB-02의 기준은 T-02입니다."
        ),
        {"units": [dict(n=n, supported=n in (4, 5)) for n in range(1, 6)]},
    )
    ledger = Ledger()
    ledger.add_passage(1, ledger_claim, ledger_claim)
    ledger.observe_mails([9])
    deps.read.mails[9] = MailText(row(9), (), "B-02 일정은 T-02 기준으로 확정", ())
    question = "메일과 일정 기준은?"
    result = run(question, deps=deps, ledger_state=ledger.dump())

    removed = [
        dict(text=ledger_claim, reason="unsupported", evidence=[1], attributed=True, layer="ledger"),
        dict(text=ledger_claim, reason="unsupported", evidence=[1]),
        dict(text=mail_claim, reason="unsupported", evidence=[2], attributed=True, layer="mail"),
    ]
    assert result.process["removed"] == removed
    [step] = _steps(result)
    assert step["verified_ledger"] == step["verified_mail"] == 1
    assert step["verified"] == step["verified_ledger"] + step["verified_mail"]

    _, turn_id = store.create_turn(chat_db.writer, question)
    assert store.finish_turn(
        chat_db.writer, turn_id, result.answer, process=result.process, mail_exists=lambda mid: mid in (1, 9)
    )
    with closing(chat_db.reader()) as reader:
        assert store.get_turn(reader, turn_id)["process"]["removed"] == removed

    report = tmp_path / "answers.jsonl"
    questions = [evaluation.Question("q", "body", (evaluation.QuestionTurn(question, (1, 9), None),))]
    evaluation.answer_all(questions, lambda q, history: result, report=report)
    assert json.loads(report.read_bytes())["turns"][0]["process"]["removed"] == removed


@pytest.mark.parametrize("keep_first", [True, False])
def test_removed_diagnostics_follow_selected_submission_after_retry(keep_first):
    claim = "1번 문서입니다."
    ledger = Ledger()
    ledger.add_passage(1, claim, claim)
    deps = setup(
        _submit(f"납품 일정입니다. [1]\n\n{claim}"),
        _verified(1),
        covered("문서 번호"),
        _submit(f"{claim} [1]" + ("\n\n납품 일정입니다. [1]" if not keep_first else "")),
    )
    result = run("납품 일정과 문서 번호는?", deps=deps, ledger_state=ledger.dump())

    expected = dict(text=claim, reason="unsupported", evidence=[1])
    if keep_first:
        expected.update(attributed=True, layer="ledger")
    assert result.process["removed"] == [expected]
    assert result.main_calls == 2
    [step] = _steps(result)
    assert step["verified"] == step["verified_ledger"] == step["verified_mail"] == 0


def test_finalize_submission_is_attributed():
    deps = setup(tool("list_mails"), _submit("메일 번호는 1입니다."), _verified(1))
    result = run("메일 번호는?", deps=deps, budget=Budget(max_calls=1))

    assert result.answer.outcome == "answered" and "limit_reached" in result.answer.notices
    assert result.main_calls == 1 and len(_main_requests(deps)) == 2
    assert _steps(result)[0]["verified"] == 1


def test_unsourced_route_answer_skips_attribution():
    answer = "**일반 지식**"
    deps = setup(_submit(answer), routed("general"))
    result = run("대상은?", deps=deps)

    assert result.answer.answer_md == answer
    assert _steps(result) == [] and result.answer.notices == ("general_answer",)
