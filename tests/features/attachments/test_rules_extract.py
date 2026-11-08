from __future__ import annotations

import io
import json
import os
import shutil
import urllib.request
from email.message import EmailMessage
from pathlib import Path

import pytest

from mailmgr.features.attachments.adapters.extract import extract
from mailmgr.features.attachments.adapters.images import image_size, to_png
from mailmgr.features.attachments.adapters.ollama import unload
from mailmgr.features.attachments.domain.rules import (
    is_decorative,
    kind_of,
    md_table,
    parse_vision_reply,
    trim_grid,
)


def test_decorative_and_kind() -> None:
    assert is_decorative(240, 64) and is_decorative(1000, 30) and not is_decorative(408, 396)
    assert kind_of("a.PNG", None) == "image" and kind_of("x.bin", "image/jpeg") == "image"
    assert kind_of("보고서.docx", None) == "document" and kind_of("a.hwp", None) == "other"
    assert kind_of(None, None) == "other"


def test_tables() -> None:
    assert trim_grid([["a", "", ""], ["", "", ""], ["b", "c", ""]]) == [["a", ""], ["b", "c"]]
    assert md_table([["h|1", "h2"], ["x\ny"]]) == "| h\\|1 | h2 |\n|---|---|\n| x y |  |"
    assert md_table([]) == ""


def test_vision_reply_parsing() -> None:
    r = parse_vision_reply("| a | b |\n|---|---|\n\n**설명:** 표 사진이다.\n둘째 줄")
    assert (r.status, r.text_md, r.description) == ("done", "| a | b |\n|---|---|", "표 사진이다. 둘째 줄")
    r = parse_vision_reply("없음\n설명: 풍경 사진")
    assert (r.text_md, r.description) == ("", "풍경 사진")
    assert parse_vision_reply("이미지가 제공되지 않았습니다. 다시 보내 주세요.").status == "refused"
    assert parse_vision_reply("").status == "refused"
    assert parse_vision_reply("본문 글자만 있다").text_md == "본문 글자만 있다"
    # 출력 한도까지 같은 행을 되풀이한 응답은 앞의 두 줄만 남긴다
    looped = "| 위치 | 글자 |\n" + "| 열 | 없음 |\n" * 40 + "설명: 사진"
    assert parse_vision_reply(looped).text_md == "| 위치 | 글자 |\n| 열 | 없음 |\n| 열 | 없음 |"


def _docx_with_merged_table() -> bytes:
    import docx

    d = docx.Document()
    d.add_heading("시험 결과", level=1)
    d.add_paragraph("본문 문단")
    t = d.add_table(rows=3, cols=3)
    for i, row in enumerate(t.rows):
        for j, cell in enumerate(row.cells):
            cell.text = f"{i}{j}"
    t.cell(0, 0).merge(t.cell(0, 1))  # 가로 병합
    t.cell(1, 2).merge(t.cell(2, 2))  # 세로 병합
    buf = io.BytesIO()
    d.save(buf)
    return buf.getvalue()


def test_docx_merged_cells_repeat_value() -> None:
    got = extract(_docx_with_merged_table(), "a.docx", None)
    assert got.status == "done" and got.extractor == "python-docx"
    assert got.text.startswith("## 시험 결과\n\n본문 문단\n\n")
    lines = got.text.splitlines()
    table = [ln for ln in lines if ln.startswith("|")]
    assert table[0] == "| 00 01 | 00 01 | 02 |"
    assert table[2] == "| 10 | 11 | 12 22 |"
    assert table[3] == "| 20 | 21 | 12 22 |"


def test_xlsx_merged_cells_repeat_value() -> None:
    import openpyxl  # type: ignore[import-untyped]

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "병합"
    ws.append(["A", "B", "C"])
    ws.append(["value", "x", None])
    ws.append([None, "y", "z"])
    ws.merge_cells("A2:A3")
    ws.merge_cells("B2:C2")
    buf = io.BytesIO()
    wb.save(buf)
    assert extract(buf.getvalue(), "a.xlsx", None).text == (
        "## 병합\n\n| A | B | C |\n|---|---|---|\n| value | x | x |\n| value | y | z |"
    )


def test_xlsx_values_and_dates() -> None:
    import datetime as dt

    import openpyxl  # type: ignore[import-untyped]

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "측정"
    ws.append(["항목", "값", "날짜"])
    ws.append(["주파수", 10.5, dt.datetime(2026, 3, 9)])
    ws.append([None, None, None])
    buf = io.BytesIO()
    wb.save(buf)
    got = extract(buf.getvalue(), "a.xlsx", None)
    assert got.text == "## 측정\n\n| 항목 | 값 | 날짜 |\n|---|---|---|\n| 주파수 | 10.5 | 2026-03-09 |"


def test_text_html_eml_and_errors() -> None:
    assert extract("안녕 cp949".encode("cp949"), "a.txt", None).text == "안녕 cp949"
    html = (
        b"<html><head><style>x{}</style></head><body><h1>T</h1><script>bad()</script><p>p</p></body></html>"
    )
    assert extract(html, "a.html", None).text == "# T\n\np"
    msg = EmailMessage()
    msg["From"] = "a@x.example"
    msg["Subject"] = "증빙"
    msg.set_content("본문입니다")
    msg.add_attachment(b"inner text", maintype="text", subtype="plain", filename="n.txt")
    msg.add_attachment(b"\x89PNG", maintype="image", subtype="png", filename="p.png")
    got = extract(msg.as_bytes(), "m.eml", None)
    assert got.status == "done"
    assert "보낸 사람: a@x.example" in got.text and "제목: 증빙" in got.text and "본문입니다" in got.text
    assert "### 첨부: n.txt\ninner text" in got.text and "### 첨부: p.png\n(텍스트 층 없음" in got.text
    assert extract(b"not a zip", "a.docx", None).status == "failed"
    assert extract(b"x", "a.hwp", None).status == "unsupported"
    assert extract(b"   ", "a.txt", None).status == "empty"


def test_images_and_unload_guard() -> None:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGBA", (2000, 500), (0, 0, 0, 0)).save(buf, format="PNG")
    assert image_size(buf.getvalue()) == (2000, 500)
    assert image_size(b"not an image") is None
    from PIL import Image as Im

    small = Im.open(io.BytesIO(to_png(buf.getvalue())))
    assert small.size == (1600, 400) and small.mode == "RGB"
    assert unload("https://api.example.com/v1", "m") is False  # 로컬 Ollama가 아니면 아무것도 보내지 않는다


# --- 로컬 비전 모델 시험(MAILMGR_TEST_LLM=1) ----------------------------------------------------
def _vision_model() -> str | None:
    if os.environ.get("MAILMGR_TEST_LLM") != "1":
        return None
    model = os.environ.get("MAILMGR_TEST_VISION_MODEL", "qwen3-vl:8b-instruct")
    try:
        with urllib.request.urlopen("http://127.0.0.1:11434/api/tags", timeout=1) as resp:
            names = {m["name"] for m in json.load(resp)["models"]}
    except OSError:
        return None
    return model if model in names else None


@pytest.mark.skipif(
    _vision_model() is None, reason="로컬 비전 모델 시험은 MAILMGR_TEST_LLM=1이고 Ollama 모델이 있을 때만"
)
def test_local_vision_reads_sample_images(extracted_dir: Path, tmp_path: Path) -> None:
    """로컬 비전 모델로 샘플 내용 이미지 3개와 스캔 PDF 1쪽을 읽는다. 거부 없이 글자·설명이 나와야 한다."""
    from mailmgr.app.assembly import ensure_default_llm, gateway, release_model
    from mailmgr.app.config import Settings
    from mailmgr.core.llm import StageConfig, load_stage, save_stage
    from mailmgr.core.store import Store
    from mailmgr.features.attachments.service import VISION_STAGE, gateway_vision

    shutil.copytree(extracted_dir, tmp_path / "data")
    store = Store(tmp_path / "data")
    conn = store.writer
    with store.batch() as c:
        ensure_default_llm(c)
        st = load_stage(c, VISION_STAGE)
        save_stage(
            c,
            StageConfig(
                st.stage,
                st.endpoint,
                str(_vision_model()),
                st.effort,
                st.system_prompt,
                st.prompt_version,
                2048,
            ),
        )
    read = gateway_vision(gateway(Settings(data_dir=tmp_path / "data")))
    hashes = [
        r[0]
        for r in conn.execute(
            "SELECT blob_hash FROM image_text WHERE status = 'pending' ORDER BY width * height DESC"
        )
    ][:3]
    scan = conn.execute(
        "SELECT blob_hash FROM attachment_text WHERE status = 'needs_vision' LIMIT 1"
    ).fetchone()
    inputs = [to_png(store.blobs.read(h)) for h in hashes]
    if scan:
        inputs.append(to_png(extract(store.blobs.read(scan[0]), "s.pdf", None).pages[0]))
    try:
        with store.batch() as c:
            for png in inputs:
                reply, _, _ = read(c, png)
                got = parse_vision_reply(reply)
                print("\n---\n", reply[:400])
                assert got.status == "done", reply
                assert got.text_md or got.description
    finally:
        with store.batch() as c:
            release_model(c, VISION_STAGE)
        store.close()


@pytest.mark.skipif(
    _vision_model() is None, reason="로컬 요약 시험은 MAILMGR_TEST_LLM=1이고 Ollama 모델이 있을 때만"
)
def test_local_summary_of_long_attachment(extracted_dir: Path, tmp_path: Path) -> None:
    """기본 요약 모델로 샘플의 가장 긴 첨부를 요약한다. 한국어 몇 문장이 나와야 한다."""
    from mailmgr.app.assembly import ensure_default_llm, gateway, release_model
    from mailmgr.app.config import Settings
    from mailmgr.core.store import Store
    from mailmgr.features.attachments.service import SUMMARY_STAGE, gateway_summarizer

    shutil.copytree(extracted_dir, tmp_path / "data")
    store = Store(tmp_path / "data")
    try:
        with store.batch() as c:
            ensure_default_llm(c)
            text = c.execute(
                "SELECT text_md FROM attachment_text WHERE status = 'done' ORDER BY length(text_md) DESC"
            ).fetchone()[0]
            summary, _, model = gateway_summarizer(gateway(Settings(data_dir=tmp_path / "data")))(c, text)
            release_model(c, SUMMARY_STAGE)
        print(f"\n[{model}] {summary}")
        assert 40 <= len(summary) <= 1200
        assert sum("가" <= ch <= "힣" for ch in summary) > 20
    finally:
        store.close()
