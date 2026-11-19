import json
from dataclasses import replace

import pytest

from mailmgr.core.llm.gateway import LlmResult
from mailmgr.features.qa import ports, tools
from mailmgr.features.qa.domain.ledger import Ledger
from mailmgr.features.qa.domain.limits import Budget
from mailmgr.features.qa.ports import FileRef, MailText, RelatedThread
from mailmgr.features.qa.reader import row_header
from mailmgr.features.qa.tools import DATA_BANNER, TOOL_RESULT_CHARS, Executor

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
    text = Executor(deps, ledger, Budget(), lambda: None).execute(tool("thread_status", mail_id=1))
    assert len(text) <= TOOL_RESULT_CHARS
    assert "외 " in text and "통" in text
    assert ledger.get(1).count == 100
    assert len(ledger.get(1).mail_ids) == 100


def _thread_result(deps):
    ledger = Ledger()
    text = Executor(deps, ledger, Budget(), lambda: None).execute(tool("thread_status", mail_id=1))
    return text, ledger


def _card_item(mail_id=1, **changes):
    return replace(
        ports.CardItem(
            "action", "납품 안내문 준비", mail_id, "납품은 11월 20일로 확정되었습니다.", "민수", "금요일"
        ),
        **changes,
    )


def test_thread_status_shows_card_summary_as_guidance_and_lines_with_roles():
    deps = setup()
    deps.read.mails[2] = MailText(row(2), (), BODY, ())
    deps.read.cards = {1: ports.ThreadCard("납품 협의", ((1, "검수 일정 요청", "request"),), (), 0)}
    text, ledger = _thread_result(deps)

    assert "카드 요약(안내용): 납품 협의" in text
    assert " · 요청 · 한 줄(안내용): 검수 일정 요청" in text
    assert "요약(안내용): 안내용 요약" in text.split("마지막 [3]", 1)[1]
    assert all(ledger.get(n).kind != "passage" for n in ledger.numbers)


def test_card_items_are_registered_as_passages_after_reverification():
    deps = setup()
    deps.read.mails[1] = replace(deps.read.mails[1], body="| 납품 확정 | 11월 20일 |")
    good = _card_item(quote="납품 확정 11월 20일")
    bad = _card_item(text="틀린 날짜 안내", quote="납품은 11월 21일로 확정되었습니다.")
    deps.read.cards = {1: ports.ThreadCard("일정 확인", (), (good, bad), 0)}
    text, ledger = _thread_result(deps)

    assert '항목:\n[3] 요청(안내용): 납품 안내문 준비 — 원문: "| 납품 확정 | 11월 20일 |"' in text
    assert "틀린 날짜 안내" not in text and "11월 21일" not in text
    assert ledger.numbers == {1, 2, 3}
    assert (ledger.get(3).kind, ledger.get(3).text) == ("passage", "| 납품 확정 | 11월 20일 |")


def test_summary_lines_and_item_text_cannot_be_cited():
    deps = setup()
    deps.read.cards = {
        1: ports.ThreadCard("스레드 요약 문구", ((1, "메일 한 줄 문구", "report"),), (_card_item(),), 0)
    }
    text, ledger = _thread_result(deps)
    assert "보고 · 한 줄(안내용): 메일 한 줄 문구" in text
    evidence = [ledger.get(n) for n in ledger.numbers]
    assert [entry.text for entry in evidence if entry.kind == "passage"] == [_card_item().quote]
    assert all(
        guidance in text and all(guidance not in repr(entry) for entry in evidence)
        for guidance in (
            "스레드 요약 문구",
            "메일 한 줄 문구",
            "납품 안내문 준비",
            "담당 민수, 기한 금요일, 안내용",
        )
    )


def test_stale_card_shows_new_mail_count():
    deps = setup()
    deps.read.cards = {1: ports.ThreadCard("납품 협의", (), (), 2)}
    text, _ = _thread_result(deps)
    assert "카드 요약(안내용): 납품 협의 · 카드 이후 새 메일 2통 — 원문으로 확인" in text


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
    assert f"(메일 번호 {first}) · 내용이 비슷함" in text
    assert f"카드 요약(안내용): 카드 안내 {first}" in text
    assert all(f"비슷한 후보 {mid} |" not in text for mid in (*related_ids, excluded, extra))
    assert {ledger.get(n).mail_id for n in ledger.numbers if ledger.get(n).kind == "meta"} == {
        1,
        *related_ids,
        first,
        second,
    }


@pytest.mark.parametrize("stage", [1, 2, 3, 4, 5])
def test_overflow_keeps_items_before_middle_mails(monkeypatch, stage):
    deps = setup()
    deps.read.mails = {
        mid: MailText(replace(row(mid), summary="메일 안내 " * 20), (), BODY, ()) for mid in range(1, 10)
    }
    deps.read.parents = {9: 5}
    deps.read.cards = {
        1: ports.ThreadCard(
            "카드 요약 유지",
            ((1, "카드의 메일별 안내 " * 10, "answer"),),
            (_card_item(3, text="오래된 항목"), _card_item(9, text="최근 항목")),
            0,
        )
    }
    related = RelatedThread(10, "기존 관련 스레드", None, 1, row(10), "subject")
    deps.read.related = (related,)
    deps.read.mails[11] = MailText(replace(row(11), thread_id=11), (), BODY, ())
    deps.search.neighbors = (
        replace(related, thread_id=11, subject="내용 이웃", last=row(11), card_summary="이웃 안내"),
    )

    full, _ = _thread_result(deps)
    limit = len(full) - 1
    for step in range(1, stage):
        monkeypatch.setattr(tools, "TOOL_RESULT_CHARS", limit)
        previous, _ = _thread_result(deps)
        if step == 4:
            # 마지막 항목까지 덜어낸 결과도 넘쳐야 기존 관련 스레드를 뺀다.
            previous = "\n".join(line for line in previous.splitlines() if "최근 항목" not in line)
        limit = len(previous) - 1
    monkeypatch.setattr(tools, "TOOL_RESULT_CHARS", limit)
    text, ledger = _thread_result(deps)

    assert len(text) <= limit
    assert "카드 요약 유지" in text and "한 줄(안내용)" not in text and "메일 안내" not in text
    assert ("내용 이웃" in text) == (stage == 1)
    assert ('"mail_id": 5' in text) == (stage < 3)
    assert ("회신 대상" in text) == (stage < 3)
    assert ("오래된 항목" in text) == (stage < 4)
    assert ("최근 항목" in text) == (stage < 5)
    assert ("항목 외 " in text) == (stage >= 4)
    assert ("기존 관련 스레드" in text) == (stage < 5)
    assert ledger.get(1).mail_ids == tuple(range(1, 10))
    assert all(f"[{n}]" in text for n in ledger.numbers)
    visible_mails = set(range(1, 10)) if stage < 3 else {1, 2, 7, 8, 9}
    if stage < 5:
        visible_mails.add(10)
    if stage == 1:
        visible_mails.add(11)
    assert {e.mail_id for n in ledger.numbers if (e := ledger.get(n)).kind == "meta"} == visible_mails
    assert {e.mail_id for n in ledger.numbers if (e := ledger.get(n)).kind == "passage"} == (
        {3, 9} if stage < 4 else {9} if stage == 4 else set()
    )


def test_thread_without_card_shows_current_output():
    text, ledger = _thread_result(setup())
    assert text.splitlines() == [
        DATA_BANNER,
        "스레드 [1]: 납품 일정 1 | 참여: 담당자 | 기간 2026-11-01 | 1통",
        f"마지막 [2] {json.dumps(row_header(row()), ensure_ascii=False)} 요약(안내용): 안내용 요약",
        "관련 스레드 없음",
    ]
    assert ledger.numbers == {1, 2}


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
    deps = setup(_answer("가장 높은 막대는 빨간색이다."), _answer("'이 이미지에 없음'."), _answer(""))
    _with_images(deps, 3)
    ledger = Ledger()
    executor = Executor(deps, ledger, Budget(), lambda: None)
    text = executor.execute(tool("ask_image", mail_id=1, question="가장 높은 막대의 색은?"))
    assert text.startswith(DATA_BANNER + "\n") and len(text) <= TOOL_RESULT_CHARS
    assert "[1] 그림1.png: 가장 높은 막대는 빨간색이다." in text
    assert "그림2.png: 이 이미지에 없음" in text and "그림3.png: 이 이미지에 없음" in text
    assert ledger.numbers == {1}
    evidence = ledger.get(1)
    assert (evidence.kind, evidence.owner_kind, evidence.part) == ("passage", "image", "image_answer")
    assert (evidence.mail_id, evidence.blob_hash, evidence.attachment_id) == (1, "h1", 1)
    assert evidence.text == "가장 높은 막대는 빨간색이다." and evidence.header["mail_id"] == 1
    assert evidence.question == "가장 높은 막대의 색은?"
    image = ledger.image(1)
    assert (image.mail_id, image.blob_hash) == (1, "h1")
    # 문서 첨부는 묻지 않는다. 메시지는 질문 글과 PNG 데이터 URL이다.
    assert [stage for stage, *_ in deps.llm.calls] == ["qa_image"] * 3
    content = deps.llm.calls[0][1][0].content
    assert content[0] == {"type": "text", "text": "가장 높은 막대의 색은?"}
    assert content[1]["type"] == "image_url"
    assert content[1]["image_url"]["url"].startswith("data:image/png;base64,")
    assert executor.steps[-1]["tool"] == "ask_image"
    assert executor.steps[-1]["conditions"] == {"mail_id": 1, "question": "가장 높은 막대의 색은?"}


def test_ask_image_asks_at_most_five_images():
    deps = setup(*(_answer(f"답 {i}") for i in range(5)))
    _with_images(deps, 7, attachment=False)
    ledger = Ledger()
    text = Executor(deps, ledger, Budget(), lambda: None).execute(
        tool("ask_image", mail_id=1, question="색은?")
    )
    assert len(deps.llm.calls) == 5
    assert [h for _, h in deps.read.png_calls] == ["h1", "h2", "h3", "h4", "h5"]
    assert "그림6.png" not in text and len(ledger.numbers) == 5


def test_ask_image_failure_is_isolated_per_image():
    deps = setup(RuntimeError("boom"), _answer("x", status="failed"), _answer("눈금은 5 단위다."))
    _with_images(deps, 3)
    ledger = Ledger()
    text = Executor(deps, ledger, Budget(), lambda: None).execute(
        tool("ask_image", mail_id=1, question="눈금은?")
    )
    assert "그림1.png: 확인하지 못함" in text and "그림2.png: 확인하지 못함" in text
    assert "[1] 그림3.png: 눈금은 5 단위다." in text
    assert ledger.numbers == {1} and ledger.get(1).blob_hash == "h3"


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
    assert (stage.max_tokens, stage.timeout, stage.num_ctx, stage.retries) == (256, 60, 8192, 1)
    assert stage.thinking is False and stage.response_format is None
    assert "이 이미지에 없음" in (stage.system_prompt or "")
