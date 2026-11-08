"""형식별 문서 텍스트 추출(첨부와 이미지 텍스트화 설계 "문서 텍스트 추출")."""

from __future__ import annotations

import datetime as dt
import email
import email.policy
import io
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from email.message import EmailMessage
from typing import Any

from mailmgr.features.attachments.domain.rules import (
    MAX_SCAN_PAGES,
    SCAN_MIN_CHARS_PER_PAGE,
    kind_of,
    md_table,
    trim_grid,
)

EXTRACTOR_VERSION = 1


@dataclass
class Extracted:
    status: str  # done · empty · unsupported · failed · needs_vision
    text: str
    extractor: str
    pages: list[bytes] = field(default_factory=list)  # 스캔 PDF의 쪽 이미지(PNG)


def extract(data: bytes, filename: str | None, mime: str | None, *, depth: int = 0) -> Extracted:
    name = (filename or "").lower()
    ext = name[name.rfind(".") :] if "." in name else ""
    try:
        if ext == ".docx":
            return _done(_docx(data), "python-docx")
        if ext in (".xlsx", ".xlsm"):
            return _done(_xlsx(data), "openpyxl")
        if ext == ".pdf":
            return _pdf(data)
        if ext in (".html", ".htm"):
            return _done(_html(_decode(data)), "html")
        if ext in (".txt", ".csv", ".md"):
            return _done(_decode(data), "text")
        if ext == ".eml" and depth < 2:
            return _done(_eml(data, depth), "email")
        if ext == ".msg" and depth < 2:
            return _done(_msg(data, depth), "olefile")
    except Exception as exc:  # 손상 파일 하나가 작업을 멈추지 않게 한다
        return Extracted("failed", f"{type(exc).__name__}: {exc}"[:500], ext.lstrip(".") or "unknown")
    return Extracted("unsupported", "", ext.lstrip(".") or "unknown")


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
    """병합 셀은 왼쪽 위 칸에만 값을 둔다(가로 병합은 같은 셀 객체가 반복되고, 세로 병합은 vMerge)."""
    rows: list[list[str]] = []
    prev_row: list[Any] = []
    for row in table.rows:
        cells = list(row.cells)
        texts: list[str] = []
        for i, c in enumerate(cells):
            same_left = i > 0 and cells[i - 1]._tc is c._tc
            same_above = i < len(prev_row) and prev_row[i]._tc is c._tc
            texts.append("" if same_left or same_above else c.text.strip())
        rows.append(texts)
        prev_row = cells
    return md_table(trim_grid(rows))


def _xlsx(data: bytes) -> str:
    import openpyxl  # type: ignore[import-untyped]

    wb = openpyxl.load_workbook(io.BytesIO(data), data_only=True)
    out: list[str] = []
    for ws in wb.worksheets:
        grid = [[_cell(v) for v in row] for row in ws.iter_rows(values_only=True)]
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
        pages = []
        for i in range(min(len(pdf), MAX_SCAN_PAGES)):
            page = pdf[i]
            image = page.render(scale=2).to_pil()
            buf = io.BytesIO()
            image.save(buf, format="PNG")
            pages.append(buf.getvalue())
            page.close()
        return Extracted("needs_vision", "", "pypdfium2", pages)
    finally:
        pdf.close()


def pdf_has_text(data: bytes) -> bool:
    return _pdf(data).status != "needs_vision"


# --- HTML --------------------------------------------------------------------------------------
def _html(html: str) -> str:
    from bs4 import BeautifulSoup
    from markdownify import markdownify

    soup = BeautifulSoup(html, "lxml")
    for t in soup(["script", "style", "head"]):
        t.decompose()
    md = markdownify(str(soup), heading_style="ATX", strip=["a", "img"])
    return "\n".join(line.rstrip() for line in md.splitlines())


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
        elif kind == "image" or (sub is not None and sub.status == "needs_vision"):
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
