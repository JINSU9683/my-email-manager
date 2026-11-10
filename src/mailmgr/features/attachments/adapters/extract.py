"""형식별 문서 텍스트 추출(첨부와 이미지 텍스트화 설계 "문서 텍스트 추출")."""

from __future__ import annotations

import datetime as dt
import email
import email.policy
import io
import re
from collections.abc import Sequence
from email.message import EmailMessage
from typing import Any

from mailmgr.core.markdown.html import markdown_of_html
from mailmgr.features.attachments.adapters.sniff import OFFICE_EXTS, OOXML, extension, sniff
from mailmgr.features.attachments.domain.result import Extracted as Extracted
from mailmgr.features.attachments.domain.rules import (
    SCAN_MIN_CHARS_PER_PAGE,
    kind_of,
    md_table,
    trim_grid,
)

EXTRACTOR_VERSION = 3


def extract(data: bytes, filename: str | None, mime: str | None, *, depth: int = 0) -> Extracted:
    detected = sniff(data, filename)
    got = _extract(data, filename, detected, depth)
    got.detected_type = detected
    return got


def _extract(data: bytes, filename: str | None, detected: str, depth: int) -> Extracted:
    try:
        if detected == "docx":
            return _done(_docx(data), "python-docx")
        if detected in ("xlsx", "xlsm"):
            return _done(_xlsx(data), "openpyxl")
        if detected == "pptx":
            return _done(_pptx(data), "python-pptx")
        if detected in {"doc", "xls", "ppt", "encrypted_ooxml", "drm_suspect"} or (
            detected == "unknown_ole" and extension(filename) in OFFICE_EXTS
        ):
            return Extracted("needs_office", "", detected)
        if detected == "pdf":
            return _pdf(data)
        if detected in ("html", "htm"):
            return _done(_html(_decode(data)), "html")
        if detected in ("txt", "csv", "md"):
            return _done(_decode(data), "text")
        if detected == "eml" and depth < 2:
            return _done(_eml(data, depth), "email")
        if detected == "msg" and depth < 2:
            return _done(_msg(data, depth), "olefile")
    except Exception:  # 손상 파일 하나가 작업을 멈추지 않게 하며 오류에 원문을 남기지 않는다
        return Extracted("needs_office" if detected in OOXML else "failed", "", detected)
    return Extracted("unsupported", "", detected)


def _done(text: str, extractor: str) -> Extracted:
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return Extracted("done" if text else "empty", text, extractor)


def _decode(data: bytes) -> str:
    for codec in ("utf-8-sig", "cp949"):
        try:
            return data.decode(codec)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


# --- Office -----------------------------------------------------------------------------------
def _docx(data: bytes) -> str:
    import docx
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    doc = docx.Document(io.BytesIO(data))
    out: list[str] = []
    for child in doc.element.body.iterchildren():
        tag = child.tag.rsplit("}", 1)[-1]
        if tag == "p":
            p = Paragraph(child, doc)
            text = p.text.strip()
            if not text:
                continue
            style = (p.style.name if p.style is not None else "") or ""
            m = re.match(r"(?:Heading|제목)\s*(\d)", style)
            if m:
                out.append("#" * min(int(m.group(1)) + 1, 6) + " " + text)
            elif style.lower() == "title":
                out.append("# " + text)
            else:
                out.append(text)
        elif tag == "tbl":
            out.append(_docx_table(Table(child, doc)))
    return "\n\n".join(out)


def _docx_table(table: Any) -> str:
    """python-docx의 논리 격자는 gridSpan·vMerge 칸을 병합 시작 셀로 해석한다."""
    rows = [[c.text.strip() for c in row.cells] for row in table.rows]
    return md_table(trim_grid(rows))


def _xlsx(data: bytes) -> str:
    import openpyxl  # type: ignore[import-untyped]

    wb = openpyxl.load_workbook(io.BytesIO(data), data_only=True)
    out: list[str] = []
    for ws in wb.worksheets:
        grid = [[_cell(v) for v in row] for row in ws.iter_rows(values_only=True)]
        for merged in ws.merged_cells.ranges:
            value = _cell(ws.cell(merged.min_row, merged.min_col).value)
            for y in range(merged.min_row - 1, merged.max_row):
                for x in range(merged.min_col - 1, merged.max_col):
                    grid[y][x] = value
        grid = trim_grid(grid)
        if grid:
            out.append(f"## {ws.title}\n\n{md_table(grid)}")
    return "\n\n".join(out)


def _cell(v: object) -> str:
    if v is None:
        return ""
    if isinstance(v, dt.datetime):
        return v.date().isoformat() if v.time() == dt.time() else v.isoformat(sep=" ", timespec="minutes")
    if isinstance(v, dt.date):
        return v.isoformat()
    return str(v)


def _pptx(data: bytes) -> str:
    from pptx import Presentation

    out: list[str] = []
    for number, slide in enumerate(Presentation(io.BytesIO(data)).slides, 1):
        parts: list[str] = []

        def shapes_text(shapes: Any, parts: list[str]) -> None:
            for shape in shapes:
                if shape.has_text_frame and shape.text.strip():
                    parts.append(shape.text)
                if shape.has_table:
                    parts.append(
                        md_table(trim_grid([[c.text for c in row.cells] for row in shape.table.rows]))
                    )
                if hasattr(shape, "shapes"):
                    shapes_text(shape.shapes, parts)

        shapes_text(slide.shapes, parts)
        if slide.has_notes_slide:
            notes = slide.notes_slide.notes_text_frame
            if notes is not None and notes.text.strip():
                parts.append("발표자 노트: " + notes.text)
        if parts:
            out.append(f"## 슬라이드 {number}\n\n" + "\n\n".join(parts))
    return "\n\n".join(out)


# --- PDF ---------------------------------------------------------------------------------------
def _pdf(data: bytes) -> Extracted:
    import pypdfium2 as pdfium  # type: ignore[import-untyped]

    pdf = pdfium.PdfDocument(data)
    try:
        texts = []
        for i in range(len(pdf)):
            page = pdf[i]
            tp = page.get_textpage()
            texts.append(tp.get_text_range().replace("\r\n", "\n").strip())
            tp.close()
            page.close()
        total = sum(len(re.sub(r"\s", "", t)) for t in texts)
        if total >= SCAN_MIN_CHARS_PER_PAGE * max(1, len(texts)):
            body = "\n\n".join(
                f"<!-- {i + 1}쪽 -->\n{t}" if len(texts) > 1 else t for i, t in enumerate(texts) if t
            )
            return _done(body, "pypdfium2")
        return Extracted("no_text_layer", "", "pypdfium2")
    finally:
        pdf.close()


def pdf_has_text(data: bytes) -> bool:
    return _pdf(data).status != "no_text_layer"


# --- HTML --------------------------------------------------------------------------------------
def _html(html: str) -> str:
    return markdown_of_html(html)


# --- 메일 파일 -----------------------------------------------------------------------------------
def _mail_text(
    headers: list[tuple[str, str | None]],
    body: str,
    atts: Sequence[tuple[str, bytes, str | None]],
    depth: int,
) -> str:
    out = [f"{k}: {v}" for k, v in headers if v]
    out += ["", body.strip()]
    for name, data, mime in atts:
        out += ["", f"### 첨부: {name}"]
        kind = kind_of(name, mime)
        sub = extract(data, name, mime, depth=depth + 1) if kind == "document" else None
        if sub is not None and sub.status == "done":
            out.append(sub.text)
        elif kind == "image" or (sub is not None and sub.status == "no_text_layer"):
            out.append("(텍스트 층 없음: 스캔본·이미지)")
        else:
            out.append("(텍스트로 바꾸지 않은 첨부)")
    return "\n".join(out)


def _eml(data: bytes, depth: int) -> str:
    msg = email.message_from_bytes(data, policy=email.policy.default)
    if not isinstance(msg, EmailMessage):
        raise ValueError("메일 형식이 아니다")
    part = msg.get_body(preferencelist=("plain", "html"))
    body = ""
    if part is not None:
        content = part.get_content()
        body = _html(content) if part.get_content_type() == "text/html" else str(content)
    atts = []
    for a in msg.iter_attachments():
        payload = a.get_payload(decode=True)
        if isinstance(payload, bytes):
            atts.append((a.get_filename() or "(이름 없음)", payload, a.get_content_type()))
    headers = [(k, msg.get(k)) for k in ("From", "Date", "To", "Cc", "Subject")]
    names = {"From": "보낸 사람", "Date": "보낸 날짜", "To": "받는 사람", "Cc": "참조", "Subject": "제목"}
    return _mail_text([(names[k], str(v) if v else None) for k, v in headers], body, atts, depth)


def _msg(data: bytes, depth: int) -> str:
    import olefile  # type: ignore[import-untyped]

    ole = olefile.OleFileIO(io.BytesIO(data))
    try:

        def prop(prefix: str, tag: str) -> bytes | None:
            path = f"{prefix}__substg1.0_{tag}"
            return ole.openstream(path).read() if ole.exists(path) else None

        def text(prefix: str, tag: int) -> str | None:
            raw = prop(prefix, f"{tag:04X}001F")
            if raw is not None:
                return raw.decode("utf-16-le", errors="replace").rstrip("\x00")
            raw = prop(prefix, f"{tag:04X}001E")
            return _decode(raw).rstrip("\x00") if raw is not None else None

        sender = text("", 0x0C1A) or ""
        addr = text("", 0x5D01) or text("", 0x0C1F) or ""
        headers = text("", 0x007D) or ""
        date = re.search(r"^Date:\s*(.+)$", headers, re.M)
        rcpts = text("", 0x0E04)
        body = text("", 0x1000) or ""
        if not body.strip():
            html = prop("", "10130102")
            body = _html(_decode(html)) if html else ""
        atts = []
        for entry in ole.listdir(streams=False, storages=True):
            if len(entry) != 1 or not entry[0].startswith("__attach_version1.0_"):
                continue
            pre = entry[0] + "/"
            blob = prop(pre, "37010102")
            if blob is None:
                continue
            name = text(pre, 0x3707) or text(pre, 0x3704) or "(이름 없음)"
            atts.append((name, blob, text(pre, 0x370E)))
        hdr = [
            ("보낸 사람", f"{sender} <{addr}>" if addr else sender),
            ("보낸 날짜", date.group(1).strip() if date else None),
            ("받는 사람", rcpts),
            ("제목", text("", 0x0037)),
        ]
        return _mail_text(hdr, body, atts, depth)
    finally:
        ole.close()
