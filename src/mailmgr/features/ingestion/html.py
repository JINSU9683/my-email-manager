"""HTML 본문 정리, 인용 분리(HTML 구조 규칙), Markdown 변환(수집 설계 문서 2·4절).

- BeautifulSoup(lxml)로 읽고 스크립트·스타일·주석을 지운다.
- Outlook 회신 머리 블록 등 표시 요소를 문서 순서대로 찾아 그 앞뒤로 문서를 자른다.
- 각 조각을 markdownify로 바꾼다. 이미지는 `![이미지](img:<해시>)` 자리표시자로 남기고, 링크는 글자만 남긴다.
"""

from __future__ import annotations

import copy
import re
from collections.abc import Callable
from typing import Any

from bs4 import BeautifulSoup, Comment, Tag

from mailmgr.core.markdown.html import TableConverter
from mailmgr.features.ingestion.domain.quotes import QuoteHeader, Segment, parse_header, split_text

_MARK = "data-mailmgr-q"
_BORDER_RE = re.compile(r"border-top\s*:\s*solid\s+#?(E1E1E1|B5C4DF)", re.I)
_SEPARATOR_RE = re.compile(r"^\s*-{3,}\s*(Original Message|원본 메시지)\s*-{3,}\s*$", re.I)
_HEADER_TEXT_RE = re.compile(r"(보낸\s*사람|From)\s*:", re.I)
_MSO_IGNORE_RE = re.compile(r"mso-list\s*:\s*ignore", re.I)
_LIST_MARK_RE = re.compile(r"^\s*(\d+[.)]|[•·▪◦●○■□-])[\s ]+")


def clean(html: str) -> BeautifulSoup:
    soup = BeautifulSoup(html, "lxml")
    for t in soup(["script", "style", "head", "meta", "link", "title", "xml"]):
        t.decompose()
    for c in soup.find_all(string=lambda s: isinstance(s, Comment)):
        c.extract()
    for span in soup.find_all("span", style=_MSO_IGNORE_RE):
        span.decompose()  # Word HTML의 목록 번호 글자(<ol>이 번호를 다시 붙인다)
    for li in soup.find_all("li"):
        first = li.find(string=True)
        if first is not None and _LIST_MARK_RE.match(first):
            first.replace_with(_LIST_MARK_RE.sub("", first, count=1))  # RTF에서 온 "1.	", "•	"
    return soup


def _is_marker(tag: Tag) -> bool:
    tag_id = tag.get("id")
    if isinstance(tag_id, str) and tag_id.lower() == "divrplyfwdmsg":
        return True
    classes: list[str] = list(tag.get("class") or [])
    if "OutlookMessageHeader" in classes or "gmail_quote" in classes:
        return True
    if tag.name == "blockquote" and tag.get("type") == "cite":
        return True
    style = tag.get("style")
    if tag.name == "div" and isinstance(style, str) and _BORDER_RE.search(style):
        return bool(_HEADER_TEXT_RE.search(tag.get_text(" ")))
    if tag.name in ("p", "div", "span") and _SEPARATOR_RE.match(tag.get_text(" ")):
        return not any(isinstance(c, Tag) and c.name in ("p", "div") for c in tag.children)
    return False


def _markers(soup: BeautifulSoup) -> list[Tag]:
    """문서 순서대로 표시 요소. 다른 표시 요소 안에 든 것은 빼되, 인용 안의 인용은 그 뒤에 따로 나온다."""
    found: list[Tag] = []
    for tag in soup.find_all(True):
        if not _is_marker(tag):
            continue
        # 다른 표시 안에 든 표시는 인용 안의 인용(Outlook 머리 블록, gmail_quote)일 때만 쓴다
        nested = any(p in found for p in tag.parents)
        if nested and tag.get("id", "") != "divRplyFwdMsg" and "gmail_quote" not in (tag.get("class") or []):
            continue
        found.append(tag)
    return found


def _cut_before(node: Tag) -> None:
    """node 앞의 모든 내용을 지운다(조상마다 앞 형제 제거)."""
    cur: Tag | None = node
    while cur is not None and cur.name != "[document]":
        for sib in list(cur.previous_siblings):
            sib.extract()
        cur = cur.parent


def _cut_from(node: Tag) -> None:
    """node와 그 뒤의 모든 내용을 지운다."""
    cur: Tag | None = node
    while cur is not None and cur.name != "[document]":
        for sib in list(cur.next_siblings):
            sib.extract()
        parent = cur.parent
        if cur is node:
            cur.extract()
        cur = parent


def _find(soup: BeautifulSoup, idx: int) -> Tag:
    tag = soup.select_one(f'[{_MARK}="{idx}"]')
    if tag is None:
        raise LookupError(f"인용 표시 {idx}를 찾지 못했다")
    return tag


def split_html(html: str, to_markdown: Callable[[Tag | BeautifulSoup], str]) -> list[Segment]:
    soup = clean(html)
    markers = _markers(soup)
    if not markers:
        return [Segment("new", to_markdown(soup))]
    for i, m in enumerate(markers):
        m[_MARK] = str(i)
    segments: list[Segment] = []
    for k in range(len(markers) + 1):
        part = copy.copy(soup)
        if k > 0:
            _cut_before(_find(part, k - 1))
        if k < len(markers):
            _cut_from(_find(part, k))
        if k == 0:
            segments.append(Segment("new", to_markdown(part)))
            continue
        head = _find(part, k - 1)
        header = _header_of(head)
        if _is_header_block(head):
            head.extract()  # 머리 블록은 header로 따로 두고 본문에서 뺀다
        segments.append(Segment("quote", to_markdown(part), header))
    return segments


def _is_header_block(tag: Tag) -> bool:
    return (
        tag.name == "div" and not ({"gmail_quote"} & set(tag.get("class") or [])) and tag.name != "blockquote"
    )


def _header_of(tag: Tag) -> QuoteHeader:
    if not _is_header_block(tag):
        return QuoteHeader(raw="")
    lines = [ln.strip() for ln in tag.get_text("\n").splitlines()]
    # "보낸 사람:" 과 값이 다른 텍스트 노드로 나뉘므로 항목 이름 다음 줄을 붙인다
    merged: list[str] = []
    for ln in lines:
        if not ln:
            continue
        if merged and merged[-1].endswith(":"):
            merged[-1] = f"{merged[-1]} {ln}"
        else:
            merged.append(ln)
    return parse_header("\n".join(merged))


class _Converter(TableConverter):
    def __init__(self, image_ref: Callable[[str], str | None], **options: Any) -> None:
        super().__init__(**options)
        self._image_ref = image_ref

    def convert_img(self, el: Tag, text: str, parent_tags: set[str]) -> str:
        src = el.get("src") or ""
        ref = self._image_ref(src if isinstance(src, str) else "")
        return f"![이미지](img:{ref})" if ref else ""

    def convert_a(self, el: Tag, text: str, parent_tags: set[str]) -> str:
        return text  # 외부 링크는 글자만 남긴다(메일 Markdown 설계 "보안")


def markdown_of(node: Tag | BeautifulSoup, image_ref: Callable[[str], str | None]) -> str:
    md = _Converter(image_ref, heading_style="ATX", bullets="-", strip=["span", "font"]).convert_soup(node)
    md = md.replace("\xa0", " ")
    md = re.sub(r"[ \t]+\n", "\n", md)
    md = re.sub(r"\n{3,}", "\n\n", md)
    return md.strip()


def segments_of_text(text: str) -> list[Segment]:
    return split_text(text)
