from dataclasses import replace

import pytest

from mailmgr.features.qa.domain.ledger import Ledger
from mailmgr.features.qa.domain.limits import Budget
from mailmgr.features.qa.ports import MailText
from mailmgr.features.qa.tools import DATA_BANNER, TOOL_RESULT_CHARS, Executor

from .fakes import row, setup, tool


def test_tool_results_have_banner_and_cap():
    deps = setup()
    ledger = Ledger()
    executor = Executor(deps, ledger, Budget(), lambda: None)
    text = executor.execute(tool("list_mails"))
    assert text.startswith(DATA_BANNER + "\n")
    assert len(text) <= TOOL_RESULT_CHARS
    assert ledger.get(1).kind == "query"
    assert "summary" not in ledger.get(2).header


def test_hundred_mail_thread_result_is_capped_with_remainder_count():
    deps = setup()
    deps.read.mails = {i: MailText(replace(row(i), subject="제목" * 200), (), "", ()) for i in range(1, 101)}
    ledger = Ledger()
    text = Executor(deps, ledger, Budget(), lambda: None).execute(tool("get_thread", mail_id=1))
    assert len(text) <= TOOL_RESULT_CHARS
    assert "외 " in text and "통" in text
    assert ledger.get(1).count == 100
    assert len(ledger.get(1).mail_ids) == 100


@pytest.mark.parametrize(
    "name,args",
    [
        ("count_mails", {"date_from": "bad"}),
        ("count_mails", {"state": "excluded"}),
        ("explore", {"task": "x", "mail_id": True}),
        ("list_mails", {"order": "bad"}),
        ("find_attachment", {"name": ""}),
        ("find_attachment", {"name": "x", "order": "bad"}),
        ("find_evidence", {"query": "x", "in_attachments": "no"}),
    ],
)
def test_invalid_arguments_never_reach_ports(name, args):
    deps = setup()
    ledger = Ledger()
    text = Executor(deps, ledger, Budget(), lambda: None).execute(tool(name, **args))
    assert "올바르지" in text
    assert not ledger.numbers and not deps.search.calls


def test_find_attachment_registers_query_with_matched_files():
    deps = setup()
    ledger = Ledger()
    text = Executor(deps, ledger, Budget(), lambda: None).execute(tool("find_attachment", name="보고서"))
    assert "첨부: 보고서.docx" in text
    query = ledger.get(1)
    assert query.kind == "query" and query.tool == "find_attachment"
    assert query.conditions == {
        "name": "보고서",
        "order": "oldest",
        "match": "substring",
        "matched_files": ["보고서.docx"],
    }
    assert query.mail_ids == (1,)
    assert deps.read.attachment_calls == [("보고서", False, 20)]
    assert "비슷한 이름" not in text


def test_find_attachment_marks_similar_names():
    """이름 벡터(③)로 찾은 줄에는 "비슷한 이름"을 붙이고 조건에 단계를 남긴다."""
    deps = setup()
    deps.read.attachment_match = "similar"
    ledger = Ledger()
    text = Executor(deps, ledger, Budget(), lambda: None).execute(tool("find_attachment", name="보고 자료"))
    assert "첨부: 보고서.docx (비슷한 이름)" in text
    assert ledger.get(1).conditions["match"] == "similar"
