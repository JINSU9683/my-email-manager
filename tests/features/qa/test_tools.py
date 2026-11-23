import json
from dataclasses import replace

import pytest

from mailmgr.core.llm.gateway import LlmResult
from mailmgr.core.llm.tools import json_instruction, parse_cli_calls, parse_json_call
from mailmgr.features.qa import ports, tools
from mailmgr.features.qa.domain.ledger import Ledger
from mailmgr.features.qa.domain.limits import Budget
from mailmgr.features.qa.explore import row_header
from mailmgr.features.qa.ports import FileRef, MailText, RelatedThread
from mailmgr.features.qa.tools import DATA_BANNER, MAIN_TOOLS, TOOL_RESULT_CHARS, Executor, validate_call

from .fakes import BODY, row, setup, tool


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
    text = Executor(deps, ledger, Budget(), lambda: None).execute(
        tool("thread_status", mail_id=1, view="mails")
    )
    assert len(text) <= TOOL_RESULT_CHARS
    assert "외 " in text and "통" in text
    assert ledger.get(1).count == 100
    assert len(ledger.get(1).mail_ids) == 100


def _thread_result(deps, **args):
    ledger = Ledger()
    text = Executor(deps, ledger, Budget(), lambda: None).execute(tool("thread_status", mail_id=1, **args))
    return text, ledger


def _card_item(mail_id=1, **changes):
    return replace(
        ports.CardItem(
            "action", "납품 안내문 준비", mail_id, "납품은 11월 20일로 확정되었습니다.", "민수", "금요일"
        ),
        **changes,
    )


def test_thread_status_shows_card_lines_with_roles_and_falls_back_to_mail_summary():
    deps = setup()
    deps.read.mails[2] = MailText(row(2), (), BODY, ())
    deps.read.cards = {1: ports.ThreadCard("납품 협의", ((1, "검수 일정 요청", "request"),), (), 0)}
    text, ledger = _thread_result(deps, view="mails")

    assert "카드 요약(안내용)" not in text
    assert " · 요청 · 한 줄(안내용): 검수 일정 요청" in text
    assert "요약(안내용): 안내용 요약" in text.split("마지막 [3]", 1)[1]
    assert all(ledger.get(n).kind != "passage" for n in ledger.numbers)


def test_card_items_are_registered_as_passages_after_reverification():
    deps = setup()
    deps.read.mails[1] = replace(deps.read.mails[1], body="| 납품 확정 | 11월 20일 |")
    good = _card_item(quote="납품 확정 11월 20일")
    bad = _card_item(text="틀린 날짜 안내", quote="납품은 11월 21일로 확정되었습니다.")
    deps.read.cards = {1: ports.ThreadCard("일정 확인", (), (good, bad), 0)}
    text, ledger = _thread_result(deps, view="items")

    assert '항목:\n[2] 요청(안내용): 납품 안내문 준비 — 원문: "| 납품 확정 | 11월 20일 |"' in text
    assert "틀린 날짜 안내" not in text and "11월 21일" not in text
    assert ledger.numbers == {1, 2}
    assert ledger.get(1).conditions == {"mail_id": 1, "view": "items"}
    assert (ledger.get(2).kind, ledger.get(2).text) == ("passage", "| 납품 확정 | 11월 20일 |")


def test_summary_lines_and_item_text_cannot_be_cited():
    deps = setup()
    deps.read.cards = {
        1: ports.ThreadCard("스레드 요약 문구", ((1, "메일 한 줄 문구", "report"),), (_card_item(),), 0)
    }
    overview, overview_ledger = _thread_result(deps)
    items, items_ledger = _thread_result(deps, view="items")
    assert "보고 · 한 줄(안내용): 메일 한 줄 문구" in overview
    assert "항목: 결정 0 · 변경 0 · 결과 0 · 요청 1 — 근거 문장은 view=items" in overview
    assert "납품 안내문 준비" not in overview and _card_item().quote not in overview
    assert "스레드 요약 문구" in overview and "스레드 요약 문구" not in items
    assert "담당 민수, 기한 금요일, 안내용" in items and "마지막" not in items
    assert overview_ledger.get(2).kind == "meta"
    assert items_ledger.get(2).text == _card_item().quote
    assert "납품 안내문 준비" not in repr(items_ledger.get(2))


def test_stale_card_shows_new_mail_count():
    deps = setup()
    deps.read.cards = {1: ports.ThreadCard("납품 협의", (), (), 2)}
    text, _ = _thread_result(deps)
    assert "카드 요약(안내용): 납품 협의 · 카드 이후 새 메일 2통 — 원문으로 확인" in text
    items, ledger = _thread_result(deps, view="items")
    assert items.splitlines()[-1] == "항목 없음"
    assert ledger.numbers == {1}


@pytest.mark.parametrize("related_count", [1, 5])
def test_similar_threads_are_labelled_and_never_duplicate_related_threads(related_count):
    deps = setup()
    deps.read.cards = {1: ports.ThreadCard("납품 협의", (), (), 0)}
    related_ids = tuple(range(2, 2 + related_count))
    excluded, first, second, extra = range(2 + related_count, 6 + related_count)
    related = tuple(
        RelatedThread(mid, f"기존 관련 스레드 {mid}", None, 1, row(mid), "subject") for mid in related_ids
    )
    neighbors = tuple(
        replace(
            related[0],
            thread_id=mid,
            subject=f"비슷한 후보 {mid}",
            last=row(mid),
            card_summary=f"카드 안내 {mid}",
        )
        for mid in (*related_ids, excluded, first, second, extra)
    )
    deps.read.related = related
    deps.read.mails.update(
        {
            mid: MailText(replace(row(mid), thread_id=mid), (), BODY, ())
            for mid in (*related_ids, first, second, extra)
        }
    )
    deps.search.neighbors = neighbors
    text, ledger = _thread_result(deps)

    lines = text.split("관련 스레드:\n", 1)[1].splitlines()
    assert len(lines) == related_count + 2
    assert all(
        f"기존 관련 스레드 {mid}" in line
        for mid, line in zip(related_ids, lines[:related_count], strict=True)
    )
    assert f"비슷한 후보 {first}" in lines[-2]
    assert f"비슷한 후보 {second}" in lines[-1]
    assert text.count("내용이 비슷함(다른 건일 수 있음)") == 2
    assert f"마지막 [{related_count + 3}] · 내용이 비슷함" in lines[-2]
    assert "안내용 요약" not in "\n".join(lines) and "카드 안내" not in text
    assert "(메일 번호" not in text
    assert all(f"비슷한 후보 {mid} |" not in text for mid in (*related_ids, excluded, extra))
    assert {ledger.get(n).mail_id for n in ledger.numbers if ledger.get(n).kind == "meta"} == {
        1,
        *related_ids,
        first,
        second,
    }


def test_thread_mails_drops_all_summaries_before_dropping_middle_mails(monkeypatch):
    deps = setup()
    deps.read.mails = {
        mid: MailText(replace(row(mid), summary="메일 안내 " * 20), (), BODY, ()) for mid in range(1, 10)
    }
    deps.read.parents = {9: 5}
    deps.read.cards = {
        1: ports.ThreadCard(
            "카드 요약 유지",
            ((1, "카드의 메일별 안내 " * 10, "answer"),),
            (),
            0,
        )
    }
    full, _ = _thread_result(deps, view="mails")
    monkeypatch.setattr(tools, "TOOL_RESULT_CHARS", len(full) - 1)
    no_summaries, ledger = _thread_result(deps, view="mails")
    assert "한 줄(안내용)" not in no_summaries and "메일 안내" not in no_summaries
    assert '"mail_id": 5' in no_summaries and "회신 대상 [6]" in no_summaries
    assert ledger.numbers == set(range(1, 11))

    limit = len(no_summaries) - 1
    monkeypatch.setattr(tools, "TOOL_RESULT_CHARS", limit)
    text, ledger = _thread_result(deps, view="mails")
    assert len(text) <= limit and "외 4통" in text
    assert '"mail_id": 5' not in text and "회신 대상" not in text and "메일 안내" not in text
    assert ledger.get(1).mail_ids == tuple(range(1, 10))
    assert [ledger.get(n).mail_id for n in sorted(ledger.numbers - {1})] == [1, 2, 7, 8, 9]
    assert all(f"[{n}]" in text for n in ledger.numbers)


def test_thread_items_drops_oldest_items_before_registering_passages(monkeypatch):
    deps = setup()
    deps.read.mails[2] = MailText(row(2), (), BODY, ())
    deps.read.cards = {
        1: ports.ThreadCard("", (), (_card_item(2, text="최근 항목"), _card_item(1, text="오래된 항목")), 0)
    }
    full, _ = _thread_result(deps, view="items")
    assert full.index("오래된 항목") < full.index("최근 항목")
    limit = len(full) - 1
    monkeypatch.setattr(tools, "TOOL_RESULT_CHARS", limit)
    text, ledger = _thread_result(deps, view="items")

    assert len(text) <= limit
    assert "항목 외 1개" in text and "[2] 요청(안내용): 최근 항목" in text and "오래된 항목" not in text
    assert ledger.get(1).mail_ids == (1, 2)
    assert ledger.numbers == {1, 2}
    assert (ledger.get(2).kind, ledger.get(2).mail_id) == ("passage", 2)


def test_thread_overview_drops_related_from_the_end_before_registering(monkeypatch):
    deps = setup()
    deps.read.related = (
        RelatedThread(10, "가까운 스레드", None, 1, row(10), "conversation"),
        RelatedThread(11, "뒤쪽 스레드", None, 1, row(11), "subject"),
    )
    full, _ = _thread_result(deps)
    limit = len(full) - 1
    monkeypatch.setattr(tools, "TOOL_RESULT_CHARS", limit)
    text, ledger = _thread_result(deps)

    assert len(text) <= limit
    assert "가까운 스레드" in text and "뒤쪽 스레드" not in text and "요약(안내용)" in text
    assert ledger.numbers == {1, 2, 3}
    assert [ledger.get(n).mail_id for n in (2, 3)] == [1, 10]


@pytest.mark.parametrize("view", ["overview", "mails", "items"])
def test_thread_views_do_not_expose_card_data_for_excluded_members(view):
    deps = setup()
    deps.read.cards = {
        1: ports.ThreadCard(
            "납품 협의", ((99, "제외 메일 안내", "request"),), (_card_item(99, text="제외 메일 항목"),), 0
        )
    }
    text, ledger = _thread_result(deps, view=view)

    assert "제외 메일" not in text
    assert ledger.get(1).mail_ids == (1,)
    assert all(ledger.get(n).mail_id != 99 for n in ledger.numbers)
    if view == "overview":
        assert "요청 0" in text


def test_thread_view_enum_is_available_in_standard_json_and_cli_tool_arguments():
    spec = next(t for t in MAIN_TOOLS if t.name == "thread_status")
    view = {"type": "string", "enum": ["overview", "mails", "items"], "default": "overview"}
    assert spec.native()["function"]["parameters"]["properties"]["view"] == view
    call = {"tool": "thread_status", "args": {"mail_id": 1, "view": "items"}}
    json_call = parse_json_call(json.dumps(call))[0]
    cli_call = parse_cli_calls(json.dumps({"calls": [{**call, "args": json.dumps(call["args"])}]}))[0]
    for cli, parsed_call in ((False, json_call), (True, cli_call)):
        advertised = json_instruction((spec,), cli=cli).splitlines()[1]
        assert json.loads(advertised)[0]["parameters"]["properties"]["view"] == view
        assert parsed_call.args == call["args"]
        validate_call(parsed_call)


def test_thread_without_card_shows_compact_overview():
    text, ledger = _thread_result(setup())
    assert text.splitlines() == [
        DATA_BANNER,
        "스레드 [1]: 납품 일정 1 | 참여: 담당자 | 기간 2026-11-01 | 1통",
        f"마지막 [2] {json.dumps(row_header(row()), ensure_ascii=False)} 요약(안내용): 안내용 요약",
        "항목: 카드 없음",
        "메일 1통 — 메일 줄은 view=mails",
        "관련 스레드 없음",
    ]
    assert ledger.numbers == {1, 2}


@pytest.mark.parametrize(
    "name,args",
    [
        ("count_mails", {"date_from": "bad"}),
        ("count_mails", {"state": "excluded"}),
        ("explore", {"task": "x", "mail_id": 1}),
        ("explore", {"task": "x", "mail_ids": [True]}),
        ("explore", {"task": "x", "mail_ids": [1, 2, 3, 4, 5, 6]}),
        ("list_mails", {"order": "bad"}),
        ("find_attachment", {"name": ""}),
        ("find_attachment", {"name": "x", "order": "bad"}),
        ("semantic_search", {"query": "x", "in_attachments": "no"}),
    ],
)
def test_invalid_arguments_never_reach_ports(name, args):
    deps = setup()
    ledger = Ledger()
    text = Executor(deps, ledger, Budget(), lambda: None).execute(tool(name, **args))
    assert "올바르지" in text
    assert not ledger.numbers and not deps.search.calls


@pytest.mark.parametrize("args", [{}, {"mail_ids": []}])
def test_explore_accepts_no_start_mail(args):
    deps = setup(tool("report", quotes=[], note=""))
    Executor(deps, Ledger(), Budget(), lambda: None).execute(tool("explore", task="찾기", **args))
    assert "sh의 find나 grep" in deps.llm.calls[0][1][0].text


def test_explore_returns_cleaned_note_after_evidence():
    deps = setup(
        tool("sh", command="cat mails/2026-11/m-000001.md"),
        tool(
            "report",
            quotes=[{"source": 2, "quote": BODY}, {"source": 1, "quote": "받는 사람: 나 <me@x>"}],
            note="  머리글과 본문을\n\t 확인했습니다.  ",
        ),
    )
    ledger = Ledger()

    text = Executor(deps, ledger, Budget(), lambda: None).execute(tool("explore", task="찾기"))

    assert ledger.numbers == {1, 2}
    evidence = "\n".join(tools.evidence_lines(ledger, (1, 2)))
    assert text == (
        f"{DATA_BANNER}\n{evidence}\n"
        "읽기·탐색 메모(근거 아님, 인용하지 않음): 머리글과 본문을 확인했습니다.\n"
        "다시 검색 사용: 0"
    )


def test_explore_returns_note_after_empty_evidence_and_search_conditions():
    deps = setup(tool("report", quotes=[], note="다른 달은 확인하지 못했습니다."))
    ledger = Ledger()
    ledger.record_search({"tool": "find_attachment", "name": "합성 파일"})

    text = Executor(deps, ledger, Budget(), lambda: None).execute(tool("explore", task="찾기"))

    assert not ledger.numbers
    assert text == (
        f"{DATA_BANNER}\n"
        '근거 없음. 찾아본 조건: [{"tool": "find_attachment", "name": "합성 파일"}]\n'
        "읽기·탐색 메모(근거 아님, 인용하지 않음): 다른 달은 확인하지 못했습니다.\n"
        "다시 검색 사용: 0"
    )


@pytest.mark.parametrize("note", ["", " \n\t "])
def test_explore_without_note_keeps_output(note):
    deps = setup(tool("report", quotes=[], note=note))
    text = Executor(deps, Ledger(), Budget(), lambda: None).execute(tool("explore", task="찾기"))

    assert text == f"{DATA_BANNER}\n근거 없음. 찾아본 조건: []\n다시 검색 사용: 0"


def test_explore_keeps_entire_note_when_evidence_fills_output():
    note = "메" * 299 + "끝"
    deps = setup(
        tool("find_attachment", name="보고서"),
        tool("report", quotes=[], note=note + "한도 밖"),
    )
    deps.read.mails = {i: MailText(replace(row(i), subject="제" * 300), (), "", ()) for i in range(1, 13)}
    ledger = Ledger()

    text = Executor(deps, ledger, Budget(), lambda: None).execute(tool("explore", task="찾기"))

    assert len(ledger.numbers) == 13
    assert len(text) == TOOL_RESULT_CHARS
    assert text.startswith(f"{DATA_BANNER}\n조회 조건 [1]")
    assert text.endswith(f"\n읽기·탐색 메모(근거 아님, 인용하지 않음): {note}\n다시 검색 사용: 0")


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
        "files": [
            {
                "blob_hash": "report",
                "name": "보고서.docx",
                "ordinal": None,
                "total": None,
                "is_latest": None,
                "first_mail_id": 1,
                "mail_count": 1,
            }
        ],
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


def _attachment_result(files, *, match="substring"):
    from mailmgr.features.qa.ports import AttachmentMatches

    deps = setup()
    mails = {r.mail_id: r for f in files for r in f.mails}
    deps.read.mails_with_attachment = lambda *args, **kwargs: AttachmentMatches(
        tuple((r, tuple(f.name for f in files if r in f.mails)) for r in mails.values()),
        match,
        tuple(files),
    )
    return deps


def _versioned_file(total=3):
    from mailmgr.features.qa.ports import AttachmentFile, FileVersion

    versions = tuple(
        FileVersion(f"h{i}", f"설계_v{i}.pdf", i, total, i == total, row(i)) for i in range(1, total + 1)
    )
    return AttachmentFile("h1", "설계_v1.pdf", row(1), (row(1), row(2)), versions[0], versions[1:])


def _find_files(files, *, match="substring"):
    ledger = Ledger()
    text = Executor(_attachment_result(files, match=match), ledger, Budget(), lambda: None).execute(
        tool("find_attachment", name="설계")
    )
    return text, ledger


def test_find_attachment_shows_version_latest_and_at_most_five_other_versions():
    file = _versioned_file(8)
    text, _ = _find_files([file])
    assert "판 1/8" in text and text.count("다른 판:") == 5
    latest = replace(
        file, blob_hash="h8", name="설계_v8.pdf", version=file.others[-1], others=(file.version,)
    )
    text, _ = _find_files([latest])
    assert "판 8/8 최신판" in text and "다른 판: 설계_v1.pdf 판 1/8" in text


def test_find_attachment_without_family_has_no_version_text():
    file = replace(_versioned_file(), version=None, others=())
    text, _ = _find_files([file])
    assert "첨부: 설계_v1.pdf" in text and "처음 [" in text and "다시 실림 [" in text
    assert "판 " not in text and "최신판" not in text and "다른 판:" not in text


def test_find_attachment_query_evidence_carries_files_and_versions():
    file = _versioned_file()
    _, ledger = _find_files([file])
    query = ledger.get(1)
    assert query.mail_ids == (1, 2) and query.count == 2
    assert query.conditions["files"] == [
        dict(
            blob_hash="h1",
            name="설계_v1.pdf",
            ordinal=1,
            total=3,
            is_latest=False,
            first_mail_id=1,
            mail_count=2,
        )
    ]
    many = [replace(file, blob_hash=f"hash{i}") for i in range(30)]
    _, ledger = _find_files(many)
    assert len(ledger.get(1).conditions["files"]) == 20


def test_find_attachment_overflow_drops_other_versions_first():
    file = replace(_versioned_file(6), name="가" * 150)
    others = tuple(replace(v, name="나" * 700) for v in file.others)
    file = replace(file, others=others, mails=tuple(row(i) for i in range(1, 10)))
    text, _ = _find_files([file])
    assert len(text) <= TOOL_RESULT_CHARS and "외 " in text
    assert text.count("다른 판:") < 5
    assert "다시 실림 [3], [4], [5], [6], [7], [8], [9], [10]" in text
    # 다른 판을 모두 뺀 다음에도 넘치면 재첨부 번호, 마지막으로 뒤쪽 파일을 뺀다.
    huge = replace(file, name="다" * 2400, others=(), mails=tuple(row(i) for i in range(1, 201)))
    text, _ = _find_files([huge])
    assert len(text) <= TOOL_RESULT_CHARS and "첨부: " + "다" * 100 in text and "외 " in text
    tail = replace(file, blob_hash="tail", name="라" * 1000, others=(), mails=(row(201),))
    text, _ = _find_files([huge, tail])
    assert "다" * 100 in text and "라" * 100 not in text and "외 " in text


def test_first_mail_outside_limit_is_registered_and_cited_by_number(qa_store):
    from mailmgr.app.qa_read import QaReader

    from .conftest import add_file, add_mail

    conn = qa_store.writer
    for mid in (1, 2):
        add_mail(conn, mid, date=f"2026-11-0{mid}T00:00:00Z")
        add_file(conn, mid)
    deps = replace(setup(), read=QaReader(conn, qa_store.data_dir, qa_store.config))
    ledger = Ledger()
    text = Executor(deps, ledger, Budget(), lambda: None).execute(
        tool("find_attachment", name="문서", order="newest", limit=1)
    )
    assert ledger.get(1).mail_ids == (2,) and ledger.get(1).count == 1
    first = next(ledger.get(n) for n in ledger.numbers if ledger.get(n).mail_id == 1)
    assert first.kind == "meta" and f"처음 [{first.number}]" in text
    assert "메일 1" in text and "2026-11-01" in text and "보낸 사람" in text
    assert "다시 실림 [" in text


def test_first_mail_metadata_keeps_sent_date_when_already_registered_as_repost():
    from mailmgr.features.qa.ports import AttachmentFile

    received = replace(row(2), date="2026-11-30")
    first = replace(row(2), date="2026-11-02")
    text, ledger = _find_files(
        [
            AttachmentFile("a", "설계.pdf", row(1), (row(1), received)),
            AttachmentFile("b", "예산.pdf", first, (received,)),
        ]
    )
    line = next(line for line in text.splitlines() if "첨부: 예산.pdf" in line)
    number = int(line.split("처음 [")[1].split("]")[0])
    assert ledger.get(number).header["date"] == "2026-11-02"


def test_similar_name_match_still_marked():
    text, ledger = _find_files([_versioned_file()], match="similar")
    assert "(비슷한 이름)" in text and ledger.get(1).conditions["match"] == "similar"


def _with_images(deps, count, *, attachment=True):
    images = tuple(
        FileRef(f"h{i}", i, f"그림{i}.png", "image", True, f"설명 {i}") for i in range(1, count + 1)
    )
    files = (*images, FileRef("doc", 99, "문서.pdf", "attachment", True, None)) if attachment else images
    deps.read.mails[1] = replace(deps.read.mails[1], files=files)
    return images


def _answer(text, status="done"):
    return LlmResult(text, 1, "fake", "fake", status=status)


def test_ask_image_registers_answers_and_skips_not_in_image():
    deps = setup(_answer("이미지 1: 가장 높은 막대는 빨간색이다.\n이미지 2: '이 이미지에 없음'."))
    _with_images(deps, 3)
    ledger = Ledger()
    executor = Executor(deps, ledger, Budget(), lambda: None)
    text = executor.execute(tool("ask_image", mail_id=1, question="가장 높은 막대의 색은?"))
    assert text.startswith(DATA_BANNER + "\n") and len(text) <= TOOL_RESULT_CHARS
    assert "[1] 그림1.png: 가장 높은 막대는 빨간색이다." in text
    assert "그림2.png: 이 이미지에 없음" in text and "그림3.png: 확인하지 못함" in text
    assert ledger.numbers == {1}
    evidence = ledger.get(1)
    assert (evidence.kind, evidence.owner_kind, evidence.part) == ("passage", "image", "image_answer")
    assert (evidence.mail_id, evidence.blob_hash, evidence.attachment_id) == (1, "h1", 1)
    assert evidence.text == "가장 높은 막대는 빨간색이다." and evidence.header["mail_id"] == 1
    assert evidence.question == "가장 높은 막대의 색은?"
    image = ledger.image(1)
    assert (image.mail_id, image.blob_hash) == (1, "h1")
    # 문서 첨부는 묻지 않는다. 메시지는 질문 글과 PNG 데이터 URL이다.
    assert [stage for stage, *_ in deps.llm.calls] == ["qa_image"]
    content = deps.llm.calls[0][1][0].content
    assert content[0] == {"type": "text", "text": "가장 높은 막대의 색은?"}
    assert [part["text"] for part in content[1::2]] == ["이미지 1", "이미지 2", "이미지 3"]
    assert all(part["image_url"]["url"].startswith("data:image/png;base64,") for part in content[2::2])
    assert executor.steps[-1]["tool"] == "ask_image"
    assert executor.steps[-1]["conditions"] == {"mail_id": 1, "question": "가장 높은 막대의 색은?"}


def test_ask_image_asks_at_most_five_images():
    deps = setup(_answer("\n".join(f"이미지 {i}: 답 {i}" for i in range(1, 6))))
    _with_images(deps, 7, attachment=False)
    ledger = Ledger()
    text = Executor(deps, ledger, Budget(), lambda: None).execute(
        tool("ask_image", mail_id=1, question="색은?")
    )
    assert len(deps.llm.calls) == 1
    assert [h for _, h in deps.read.png_calls] == ["h1", "h2", "h3", "h4", "h5"]
    assert "그림6.png" not in text and len(ledger.numbers) == 5


@pytest.mark.parametrize("failure", [RuntimeError("boom"), _answer("x", status="failed")])
def test_ask_image_call_failure_marks_all_images(failure):
    deps = setup(failure)
    _with_images(deps, 3)
    ledger = Ledger()
    text = Executor(deps, ledger, Budget(), lambda: None).execute(
        tool("ask_image", mail_id=1, question="눈금은?")
    )
    assert "그림1.png: 확인하지 못함" in text and "그림2.png: 확인하지 못함" in text
    assert "그림3.png: 확인하지 못함" in text
    assert len(deps.llm.calls) == 1 and not ledger.numbers


def test_ask_image_skips_broken_image_and_keeps_evidence_on_correct_file(monkeypatch):
    deps = setup(_answer("이미지 1: 눈금은 5 단위다.\n이미지 2 - 형식 오류"))
    _with_images(deps, 3)
    read = deps.read.image_png
    monkeypatch.setattr(
        deps.read, "image_png", lambda mid, digest: None if digest == "h1" else read(mid, digest)
    )
    ledger = Ledger()
    text = Executor(deps, ledger, Budget(), lambda: None).execute(
        tool("ask_image", mail_id=1, question="눈금은?")
    )
    assert "그림1.png: 확인하지 못함" in text and "그림3.png: 확인하지 못함" in text
    assert "[1] 그림2.png: 눈금은 5 단위다." in text
    assert ledger.numbers == {1} and ledger.get(1).blob_hash == "h2"
    assert len(deps.llm.calls[0][1][0].content) == 5


def test_ask_image_cancellation_is_not_swallowed():
    deps = setup(InterruptedError("stopped"))
    _with_images(deps, 2)
    with pytest.raises(InterruptedError):
        Executor(deps, Ledger(), Budget(), lambda: None).execute(
            tool("ask_image", mail_id=1, question="색은?")
        )


def test_ask_image_without_content_images():
    deps = setup()
    ledger = Ledger()
    text = Executor(deps, ledger, Budget(), lambda: None).execute(
        tool("ask_image", mail_id=2, question="색은?")
    )
    assert "내용 이미지 없음" in text and not deps.llm.calls and not ledger.numbers


@pytest.mark.parametrize(
    "args",
    [
        {"mail_id": 1},
        {"question": "색은?"},
        {"mail_id": 0, "question": "색은?"},
        {"mail_id": 1, "question": ""},
        {"mail_id": 1, "question": "가" * 301},
        {"mail_id": "1", "question": "색은?"},
        {"mail_id": 1, "question": "색은?", "extra": True},
    ],
)
def test_ask_image_invalid_arguments_never_reach_ports(args):
    deps = setup()
    _with_images(deps, 1)
    text = Executor(deps, Ledger(), Budget(), lambda: None).execute(tool("ask_image", **args))
    assert "올바르지" in text
    assert not deps.llm.calls and not getattr(deps.read, "png_calls", [])


def test_qa_image_stage_defaults():
    from mailmgr.core.llm.defaults import default_stages

    stage = default_stages()["qa_image"]
    assert (stage.endpoint, stage.model) == ("ollama", "qwen3-vl:8b-instruct")
    assert (stage.max_tokens, stage.timeout, stage.num_ctx, stage.retries) == (1024, 60, 8192, 1)
    assert stage.thinking is False and stage.response_format is None
    assert "이 이미지에 없음" in (stage.system_prompt or "")


def test_main_tools_other_than_sh_keep_their_baseline_schemas():
    from hashlib import sha256

    # 기준 aaee172에서 grep을 제외하면 두 모드의 나머지 도구 이름·설명·인자가 같아야 한다.
    hashes = []
    for specs in (tools.MAIN_TOOLS, tools.DIRECT_TOOLS):
        names = {spec.name for spec in specs}
        assert "sh" in names and "grep" not in names
        snapshot = json.dumps([spec.native() for spec in specs if spec.name != "sh"], sort_keys=True)
        hashes.append(sha256(snapshot.encode()).hexdigest())
    assert hashes == [
        "95249706d8ebd2d5ef129b515e3074b9176dcc4eabb81c45f0890f82217a0eb1",
        "07fa08aa6beba8fec79670e975c917dc9109c33478cf605fe0603085a60bce3a",
    ]
