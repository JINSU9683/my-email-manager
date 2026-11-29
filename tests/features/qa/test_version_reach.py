import json
from dataclasses import replace

import pytest
from langchain_core.messages import ToolMessage

from mailmgr.features.qa.domain.answer import compose, parse_draft
from mailmgr.features.qa.domain.ledger import Ledger
from mailmgr.features.qa.domain.limits import Budget
from mailmgr.features.qa.explore import explore
from mailmgr.features.qa.ports import Candidate, FileRef, FileVersion, MailText, SearchOutcome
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
    deps = versioned(tool("sh", command="cat mails/2026-11/m-000001.md"), tool("report", quotes=[], note=""))
    payload, _ = read_payload(deps)
    (note,) = payload["versions"]
    assert "판 1/3" in note and "최신판은 검토_v3.pdf" in note
    assert "처음 [" in note and "mail:3" in note
    deps = versioned(
        tool("sh", command="cat mails/2026-11/m-000001.md"), tool("report", quotes=[], note=""), digest="h3"
    )
    payload, _ = read_payload(deps)
    assert "판 3/3" in payload["versions"][0] and "최신판" in payload["versions"][0]


def test_read_mail_file_without_family_has_no_version():
    deps = versioned(
        tool("sh", command="cat mails/2026-11/m-000001.md"), tool("report", quotes=[], note=""), family=False
    )
    ledger = Ledger()
    payload, result = read_payload(deps, ledger)
    assert "검토_v1.pdf" in payload["output"] and "versions" not in payload
    assert not ledger.numbers and result.evidence == ()


def test_read_latest_version_has_note():
    deps = versioned(
        tool("sh", command="cat mails/2026-11/m-000001.a1.md"),
        tool("report", quotes=[], note=""),
        digest="h3",
    )
    payload, result = read_payload(deps)
    assert payload["versions"] == ["이 파일은 판 3/3, 최신판이다."]
    assert result.evidence == (1,)


@pytest.mark.parametrize("digest,family", [("h1", True), ("h3", True), ("h1", False)])
def test_search_attachment_name_is_sent_and_quoted_version_is_reported(digest, family):
    deps = versioned({"quotes": [{"source": 1, "quote": BODY}]}, digest=digest, family=family)
    deps.search.outcomes = [
        SearchOutcome((Candidate(row(), "attachment", "attachment_text", 7, digest, BODY),), False)
    ]
    ledger = Ledger()
    text = Executor(deps, ledger, Budget(), lambda: None).execute(tool("semantic_search", query="검토"))
    (source,) = deps.llm.calls[0][1][0].text.splitlines()[2:]
    assert source.startswith("[원천 1] (첨부 글) mail:1·")
    assert f"·첨부: 검토_v{digest[-1]}.pdf: {BODY}" in source
    assert ("조회 조건 [" in text) == family
    if family:
        assert ("최신판은 검토_v3.pdf" in text) if digest == "h1" else ("판 3/3 최신판" in text)
    assert len(text) <= TOOL_RESULT_CHARS
    assert deps.search.calls[0][1]["limit"] == 8


@pytest.mark.parametrize("name", ["body", "read", "semantic_search"])
def test_version_text_registered_as_query_evidence_and_citable(name):
    responses = (
        [{"quotes": [{"source": 1, "quote": BODY}]}]
        if name == "semantic_search"
        else [
            tool("sh", command="cat mails/2026-11/m-000001.a1.md"),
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
        else tool("explore", task="판 확인", start_from=[1])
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
    deps = versioned({"quotes": [{"source": i, "quote": BODY} for i in range(1, 9)]})
    candidate = Candidate(row(), "attachment", "attachment_text", 7, "h1", BODY)
    deps.search.outcomes = [SearchOutcome((candidate,) * 8, False)]
    ledger = Ledger()
    text = Executor(deps, ledger, Budget(), lambda: None).execute(tool("semantic_search", query="검토"))
    queries = [ledger.get(n) for n in ledger.numbers if ledger.get(n).kind == "query"]
    assert len(queries) == 1
    assert text.count("조회 조건 [") == 1 and BODY in text
    sources = deps.llm.calls[0][1][0].text.splitlines()[2:]
    assert [line.split("]", 1)[0] for line in sources] == [f"[원천 {i}" for i in range(1, 9)]
    assert "·첨부: 검토_v1.pdf" in sources[0]
    assert all("·첨부:" not in line for line in sources[1:])
    assert "판 1/3" in text


@pytest.mark.parametrize("name", ["body", "read", "semantic_search"])
def test_hidden_latest_version_never_leaks_through_version_notes(name):
    responses = (
        [{"quotes": [{"source": 1, "quote": BODY}]}]
        if name == "semantic_search"
        else [
            tool("sh", command="cat mails/2026-11/m-000001.a1.md"),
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
        else tool("explore", task="판 확인", start_from=[1])
    )
    text = Executor(deps, ledger, Budget(), lambda: None).execute(call)
    assert "판 1/3" in text
    assert "검토_v3.pdf" not in text + str(deps.llm.calls)
    queries = [ledger.get(n) for n in ledger.numbers if ledger.get(n).kind == "query"]
    assert queries[0].conditions["files"][0]["is_latest"] is False
    assert len(queries[0].conditions["files"]) == 1


def test_versioned_attachment_headers_fit_grader_budget_with_long_names():
    deps = versioned({"quotes": []}, tool("report", quotes=[]), input_chars=4000)
    long_name = "검토\n" * 2000 + ".pdf"
    deps.read.mails[1] = replace(
        deps.read.mails[1], files=(replace(deps.read.mails[1].files[0], name=long_name),)
    )
    deps.read.versions["h1"] = tuple(replace(v, name=long_name) for v in deps.read.versions["h1"])
    candidate = Candidate(row(), "attachment", "attachment_text", 7, "h1", '"\\\n' * 10000)
    deps.search.outcomes = [SearchOutcome((candidate,) * 8, False)]
    ledger = Ledger()
    Executor(deps, ledger, Budget(), lambda: None).execute(
        tool("semantic_search", query="검토", in_attachments=True)
    )
    message = deps.llm.calls[0][1][0].text
    assert len(message) + 700 <= deps.llm.input_chars("qa_semantic_search", body_only=True)
    sources = message.splitlines()[2:]
    assert len(sources) == 8
    first_fields = sources[0].split("·첨부: ", 1)[1].split(": ", 1)[0]
    assert 0 < len(first_fields) <= 150
    assert all("·첨부:" not in line for line in sources[1:])
