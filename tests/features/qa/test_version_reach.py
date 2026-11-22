import json
from dataclasses import replace

import pytest
from langchain_core.messages import ToolMessage

from mailmgr.features.qa.domain.answer import compose, parse_draft
from mailmgr.features.qa.domain.ledger import Ledger
from mailmgr.features.qa.domain.limits import Budget
from mailmgr.features.qa.ports import Candidate, FileRef, FileVersion, MailText, SearchOutcome
from mailmgr.features.qa.reader import explore
from mailmgr.features.qa.tools import TOOL_RESULT_CHARS, Executor
from mailmgr.features.qa.verify import verify

from .fakes import BODY, row, setup, tool


def versioned(*responses, digest="h1", family=True, **kwargs):
    deps = setup(*responses, **kwargs)
    versions = tuple(FileVersion(f"h{i}", f"검토_v{i}.pdf", i, 3, i == 3, row(i)) for i in (1, 2, 3))
    deps.read.mails.update({i: MailText(row(i), (), BODY, ()) for i in (2, 3)})
    deps.read.mails[1] = replace(
        deps.read.mails[1],
        files=(FileRef(digest, 7, f"검토_v{digest[-1]}.pdf", "attachment", True, None),),
    )
    deps.read.files[(1, digest)] = BODY
    deps.read.versions = {digest: versions} if family else {}
    return deps


def read_payload(deps, ledger=None):
    result = explore(
        "판 확인",
        deps=deps,
        ledger=ledger or Ledger(),
        budget=Budget(),
        check_cancel=lambda: None,
        mail_ids=[1],
    )
    payload = next(m for m in deps.llm.calls[-1][1] if isinstance(m, ToolMessage))
    return json.loads(payload.text.split("\n", 1)[1]), result


def test_read_mail_files_carry_version_and_latest():
    deps = versioned(tool("read_file", mail_id=1), tool("report", quotes=[], note=""))
    payload, _ = read_payload(deps)
    note = payload["files"][0]["version_note"]
    assert "판 1/3" in note and "최신판은 검토_v3.pdf" in note
    assert "처음 [" in note and "메일 3" in note
    deps = versioned(tool("read_file", mail_id=1), tool("report", quotes=[], note=""), digest="h3")
    payload, _ = read_payload(deps)
    assert "판 3/3" in payload["files"][0]["version_note"] and "최신판" in payload["files"][0]["version_note"]


def test_read_mail_file_without_family_has_no_version():
    deps = versioned(tool("read_file", mail_id=1), tool("report", quotes=[], note=""), family=False)
    ledger = Ledger()
    payload, result = read_payload(deps, ledger)
    assert payload["files"][0] == dict(
        blob_hash="h1",
        attachment_id=7,
        name="검토_v1.pdf",
        kind="attachment",
        has_text=True,
        description=None,
    )
    assert not ledger.numbers and result.evidence == ()


def test_read_file_latest_version_has_note():
    deps = versioned(
        tool("read_file", mail_id=1, blob_hash="h3"), tool("report", quotes=[], note=""), digest="h3"
    )
    payload, result = read_payload(deps)
    assert payload["version_note"] == "이 파일은 판 3/3, 최신판이다."
    assert payload["version_evidence"] in result.evidence


@pytest.mark.parametrize("digest,family", [("h1", True), ("h3", True), ("h1", False)])
def test_search_candidate_attachment_header_shows_version(digest, family):
    deps = versioned(
        {"candidates": [{"n": 1, "relevant": True, "quotes": [BODY]}]}, digest=digest, family=family
    )
    deps.search.outcomes = [
        SearchOutcome((Candidate(row(), "attachment", "attachment_text", 7, digest, BODY),), False)
    ]
    ledger = Ledger()
    text = Executor(deps, ledger, Budget(), lambda: None).execute(tool("semantic_search", query="검토"))
    sent = json.loads(deps.llm.calls[0][1][0].text.split("\n", 1)[1])
    header = sent["candidates"][0]["header"]
    assert f"검토_v{digest[-1]}.pdf" in header["file"]
    assert ("판 " in header["file"]) == family
    if family:
        assert (
            ("최신판은 검토_v3.pdf" in header["file"])
            if digest == "h1"
            else ("판 3/3 최신판" in header["file"])
        )
        assert len(header["file"]) <= 120 and "\n" not in header["file"]
        assert "판 " in text and "조회 조건 [" in text
    assert len(text) <= TOOL_RESULT_CHARS
    assert deps.search.calls[0][1]["limit"] == 8


@pytest.mark.parametrize("name", ["body", "read_file", "semantic_search"])
def test_version_text_registered_as_query_evidence_and_citable(name):
    responses = (
        [{"candidates": [{"n": 1, "relevant": True, "quotes": [BODY]}]}]
        if name == "semantic_search"
        else [
            tool("read_file", mail_id=1, **({"blob_hash": "h1"} if name == "read_file" else {})),
            tool("report", quotes=[], note=""),
        ]
    )
    deps = versioned(*responses, {"units": [{"n": 1, "supported": True}]})
    if name == "semantic_search":
        deps.search.outcomes = [
            SearchOutcome((Candidate(row(), "attachment", "attachment_text", 7, "h1", BODY),), False)
        ]
    ledger = Ledger()
    call = (
        tool(name, query="검토")
        if name == "semantic_search"
        else tool("explore", task="판 확인", mail_ids=[1])
    )
    text = Executor(deps, ledger, Budget(), lambda: None).execute(call)
    queries = [ledger.get(n) for n in ledger.numbers if ledger.get(n).kind == "query"]
    assert len(queries) == 1
    query = queries[0]
    assert f"조회 조건 [{query.number}]" in text
    assert query.conditions["files"] == [
        dict(
            blob_hash="h1",
            name="검토_v1.pdf",
            ordinal=1,
            total=3,
            is_latest=False,
            first_mail_id=1,
            mail_count=1,
        ),
        dict(
            blob_hash="h3",
            name="검토_v3.pdf",
            ordinal=3,
            total=3,
            is_latest=True,
            first_mail_id=3,
            mail_count=1,
        ),
    ]
    draft = parse_draft(f"최신판은 검토_v3.pdf입니다. [{query.number}]", known=ledger.numbers)
    keep = verify(draft, deps=deps, ledger=ledger, budget=Budget(), check_cancel=lambda: None)
    sent = json.loads(deps.llm.calls[-1][1][0].text.split("\n", 1)[1])
    item = sent["units"][0]["evidence"][0]
    assert item["kind"] == "query" and item["conditions"]["files"][1]["is_latest"] is True
    assert {r["mail_id"] for r in item["rows"]} == {1, 3}
    assert keep == (0,) and "검토_v3.pdf" in compose(draft, ledger, keep=keep).answer_md


def test_repeated_attachment_candidates_share_version_query_and_keep_passages():
    deps = versioned({"candidates": [{"n": i, "relevant": True, "quotes": [BODY]} for i in range(1, 9)]})
    candidate = Candidate(row(), "attachment", "attachment_text", 7, "h1", BODY)
    deps.search.outcomes = [SearchOutcome((candidate,) * 8, False)]
    ledger = Ledger()
    text = Executor(deps, ledger, Budget(), lambda: None).execute(tool("semantic_search", query="검토"))
    queries = [ledger.get(n) for n in ledger.numbers if ledger.get(n).kind == "query"]
    assert len(queries) == 1
    assert text.count("조회 조건 [") == 1 and BODY in text
    sent = json.loads(deps.llm.calls[0][1][0].text.split("\n", 1)[1])
    assert [c["n"] for c in sent["candidates"]] == list(range(1, 9))
    assert {c["header"]["version_evidence"] for c in sent["candidates"]} == {queries[0].number}


@pytest.mark.parametrize("name", ["body", "read_file", "semantic_search"])
def test_hidden_latest_version_never_leaks_through_version_notes(name):
    responses = (
        [{"candidates": [{"n": 1, "relevant": True, "quotes": [BODY]}]}]
        if name == "semantic_search"
        else [
            tool("read_file", mail_id=1, **({"blob_hash": "h1"} if name == "read_file" else {})),
            tool("report", quotes=[], note=""),
        ]
    )
    deps = versioned(*responses)
    # 실제 읽기 포트는 처음 실린 메일이 대상이 아닌 최신판을 제외한다.
    deps.read.versions["h1"] = deps.read.versions["h1"][:2]
    deps.read.mails.pop(3)
    if name == "semantic_search":
        deps.search.outcomes = [
            SearchOutcome((Candidate(row(), "attachment", "attachment_text", 7, "h1", BODY),), False)
        ]
    ledger = Ledger()
    call = (
        tool(name, query="검토")
        if name == "semantic_search"
        else tool("explore", task="판 확인", mail_ids=[1])
    )
    text = Executor(deps, ledger, Budget(), lambda: None).execute(call)
    assert "판 1/3" in text
    assert "검토_v3.pdf" not in text + str(deps.llm.calls)
    queries = [ledger.get(n) for n in ledger.numbers if ledger.get(n).kind == "query"]
    assert queries[0].conditions["files"][0]["is_latest"] is False
    assert len(queries[0].conditions["files"]) == 1


def test_versioned_attachment_headers_fit_grader_budget_with_long_names():
    deps = versioned({"candidates": []}, input_chars=4000)
    long_name = "검토\n" * 2000 + ".pdf"
    deps.read.mails[1] = replace(
        deps.read.mails[1], files=(replace(deps.read.mails[1].files[0], name=long_name),)
    )
    deps.read.versions["h1"] = tuple(replace(v, name=long_name) for v in deps.read.versions["h1"])
    candidate = Candidate(row(), "attachment", "attachment_text", 7, "h1", '"\\\n' * 10000)
    deps.search.outcomes = [SearchOutcome((candidate,) * 8, False)]
    ledger = Ledger()
    ledger.research_used = 2
    Executor(deps, ledger, Budget(), lambda: None).execute(tool("semantic_search", query="검토"))
    message = deps.llm.calls[0][1][0].text
    assert len(message) + 700 <= 4000
    sent = json.loads(message.split("\n", 1)[1])
    assert len(sent["candidates"]) == 8
    assert all(
        len(c["header"]["file"]) <= 100 and "\n" not in c["header"]["file"] for c in sent["candidates"]
    )
