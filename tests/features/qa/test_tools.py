from dataclasses import replace

import pytest

from mailmgr.core.llm.gateway import LlmResult
from mailmgr.features.qa.domain.ledger import Ledger
from mailmgr.features.qa.domain.limits import Budget
from mailmgr.features.qa.ports import FileRef, MailText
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
    text = Executor(deps, ledger, Budget(), lambda: None).execute(tool("thread_status", mail_id=1))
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
