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
