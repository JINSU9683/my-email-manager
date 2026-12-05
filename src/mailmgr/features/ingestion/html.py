"""HTML 본문 정리, 인용 분리(HTML 구조 규칙), Markdown 변환(수집 설계 문서 2·4절).

- BeautifulSoup(lxml)로 읽고 스크립트·스타일·주석을 지운다.
- Outlook 회신 머리 블록 등 표시 요소를 문서 순서대로 찾아 그 앞뒤로 문서를 자른다(복사 없이 차례로 나눈다).
- 각 조각을 markdownify로 바꾼다. 이미지는 `![이미지](img:<해시>)` 자리표시자로 남기고, 링크는 글자만 남긴다.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from copy import copy
from typing import Any

from bs4 import BeautifulSoup, Comment, Tag

from mailmgr.core.markdown.html import TableConverter
from mailmgr.features.ingestion.domain.quotes import (
    QuoteHeader,
    Segment,
    attach_wrote_lines,
    continue_header,
    header_field,
    header_starts,
    leading_header,
    parse_header,
    parse_wrote,
    split_nested,
    split_text,
)

_MARK = "data-mailmgr-q"
_MARK_RE = re.compile(r'data-mailmgr-q="(\d+)"')
_BORDER_RE = re.compile(r"border-top\s*:\s*solid\s+#?(E1E1E1|B5C4DF)", re.I)
_SEPARATOR_RE = re.compile(r"^\s*-{3,}\s*(Original Message|원본 메시지)\s*-{3,}\s*$", re.I)
_HEADER_TEXT_RE = re.compile(r"(보낸\s*사람|From)\s*:", re.I)
_MSO_IGNORE_RE = re.compile(r"mso-list\s*:\s*ignore", re.I)
_LINE_BREAK_RE = re.compile(r"[\r\n]+")
_PRE_STYLE_RE = re.compile(r"white-space\s*:\s*(pre|pre-wrap|pre-line|break-spaces)\b", re.I)
_LIST_MARK_RE = re.compile(r"^\s*(\d+[.)]|[•·▪◦●○■□-])[\s ]+")


def clean(html: str, parser: str = "lxml") -> BeautifulSoup:
    soup = BeautifulSoup(html, parser)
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
    _join_source_lines(soup)
    return soup


def _join_source_lines(soup: BeautifulSoup) -> None:
    """원문 글자 안의 줄바꿈을 브라우저처럼 공백으로 바꾼다. 줄은 `<br>`과 블록 경계로만 생긴다.

    Outlook은 원문을 일정 길이에서 끊어 저장한다. 경로 구분자인 `&gt;` 앞에서 끊기면
    화면에서 한 줄인 경로가 `>`로 시작하는 메일 인용으로 잘릴 수 있다.
    줄바꿈이 화면에 보이는 요소(pre·textarea·white-space: pre 계열) 안의 글자는 그대로 둔다.
    """
    for text in soup.find_all(string=_LINE_BREAK_RE):
        if any(_keeps_line_breaks(parent) for parent in text.parents):
            continue
        text.replace_with(_LINE_BREAK_RE.sub(" ", text))


def _keeps_line_breaks(tag: Tag) -> bool:
    if tag.name in ("pre", "textarea", "listing", "plaintext", "xmp"):
        return True
    style = tag.get("style")
    return isinstance(style, str) and bool(_PRE_STYLE_RE.search(style))


def _is_marker(tag: Tag) -> bool:
    if _is_outlook_reply_marker(tag):
        return True
    classes: list[str] = list(tag.get("class") or [])
    if "OutlookMessageHeader" in classes or "gmail_quote" in classes:
        return True
    if tag.name == "blockquote" and tag.get("type") == "cite":
        return True
    style = tag.get("style")
    if tag.name == "div" and isinstance(style, str) and _BORDER_RE.search(style):
        return bool(_HEADER_TEXT_RE.search(tag.get_text(" "))) or any(
            header_starts(line) for line in _header_lines(tag)
        )
    if tag.name in ("p", "div", "span") and _SEPARATOR_RE.match(tag.get_text(" ")):
        return not any(isinstance(c, Tag) and c.name in ("p", "div") for c in tag.children)
    return False


def _is_outlook_reply_marker(tag: Tag) -> bool:
    tag_id = tag.get("id")
    return isinstance(tag_id, str) and tag_id.lower() == "divrplyfwdmsg"


def _markers(soup: BeautifulSoup) -> list[Tag]:
    """문서 순서대로 표시 요소. 다른 표시 요소 안에 든 것은 빼되, 인용 안의 인용은 그 뒤에 따로 나온다."""
    found: list[Tag] = []
    for tag in soup.find_all(True):
        if not _is_marker(tag):
            continue
        # 다른 표시 안에 든 표시는 인용 안의 인용(Outlook 머리 블록, gmail_quote)일 때만 쓴다
        nested = any(p in found for p in tag.parents)
        if _gmail_body_of(tag, found):
            continue
        if nested and tag.get("id", "") != "divRplyFwdMsg" and "gmail_quote" not in (tag.get("class") or []):
            continue
        found.append(tag)
    return found


def _has_header_line(tag: Tag) -> bool:
    """회신 표시 안에 머리 항목 줄(이름이 깨진 줄 포함)이 하나라도 있다.

    비어 있거나 인사말 같은 본문만 든 표시는 뒤에 머리 블록이 이어질 때만 인용 경계다(2026-12-05: 머리글을
    지운 회신에서 표시 안 "안녕하세요"를 머리로 본 머리 없는 인용이 파싱 실패로 남았다).
    """
    if not tag.get_text(strip=True):
        return False
    return any(
        header_field(line) is not None or header_starts(line) or parse_wrote(line).sent_local is not None
        for line in _header_lines(tag)
    )


def _quote_boundaries(soup: BeautifulSoup) -> list[Tag]:
    markers = _markers(soup)
    empty_outlook = [
        i
        for i, tag in enumerate(markers)
        if tag.name == "div" and _is_outlook_reply_marker(tag) and not _has_header_line(tag)
    ]
    if not empty_outlook:
        return markers

    # 비어 있는 회신 표시 뒤에 머리가 있는지 검사한다. 앞 본문과 연결된 DOM은 실제로 자를 때까지 보존한다.
    probe = copy(soup)
    probe_markers = _markers(probe)
    spacers: set[int] = set()
    for i in empty_outlook:
        part = _split_at(probe, probe_markers[i])
        if i + 1 < len(probe_markers):
            probe = _split_at(part, probe_markers[i + 1])
        probe_markers[i].extract()
        if leading_header(markdown_of(part, lambda _: None)) is None:
            spacers.add(i)
    return [tag for i, tag in enumerate(markers) if i not in spacers]


def marker_index(raw_html: str | None) -> int | None:
    """`split_html`이 자른 인용 조각 HTML에서 그 조각을 연 표시 요소의 순번.

    표시 요소로 자른 조각이 아니면 None.
    """
    found = _MARK_RE.search(raw_html or "")
    return int(found.group(1)) if found else None


def marker_offsets(html: str) -> list[int] | None:
    """원문 HTML에서 표시 요소 시작 태그의 글자 위치(`split_html`의 표시 요소 순서). 진단 발췌 전용.

    lxml은 원문 위치를 주지 않아 위치를 아는 `html.parser`로 다시 읽는다. 두 파서가 같은 표시 요소 목록을
    내지 않으면(어긋난 HTML) 위치를 믿을 수 없으므로 None이다.
    """
    located = _quote_boundaries(clean(html, "html.parser"))
    if [_marker_key(t) for t in located] != [_marker_key(t) for t in _quote_boundaries(clean(html))]:
        return None
    line_starts = [0, *(m.end() for m in re.finditer(r"\n", html))]
    offsets = []
    for tag in located:
        if tag.sourceline is None or tag.sourcepos is None:
            return None
        offsets.append(line_starts[tag.sourceline - 1] + tag.sourcepos)
    return offsets


def _marker_key(tag: Tag) -> tuple[str, str, tuple[str, ...]]:
    tag_id = tag.get("id")
    return tag.name, tag_id if isinstance(tag_id, str) else "", tuple(tag.get("class") or [])


def _classes(tag: Tag) -> set[str]:
    return set(tag.get("class") or [])


def _gmail_body_of(tag: Tag, found: list[Tag]) -> bool:
    """Gmail 인용 `div.gmail_quote`(머리글 줄 `gmail_attr` + `blockquote.gmail_quote`)의 본문 쪽이다.

    본문을 따로 자르면 머리글 줄만 든 조각과 머리 없는 인용으로 갈라진다(2026-11-26 파일럿 e2e).
    """
    parent = tag.parent
    return (
        tag.name == "blockquote"
        and parent is not None
        and parent in found
        and parent.name == "div"
        and "gmail_quote" in _classes(parent)
        and _gmail_attr(parent) is not None
    )


def _gmail_attr(tag: Tag) -> Tag | None:
    if tag.name != "div" or "gmail_quote" not in _classes(tag):
        return None
    attr = tag.find(class_="gmail_attr", recursive=False)
    return attr if isinstance(attr, Tag) else None


def _is_header_block(tag: Tag) -> bool:
    return (
        tag.name == "div" and not ({"gmail_quote"} & set(tag.get("class") or [])) and tag.name != "blockquote"
    )


def _header_of(tag: Tag) -> QuoteHeader:
    if (attr := _gmail_attr(tag)) is not None:
        # <br>로 나눈 줄을 지킨다. 공백 하나로 이으면 전달 머리글(구분선·보낸사람·Date·To)이
        # 한 줄이 되어 항목을 모두 잃고, 한 줄 머리글도 "&lt;<a>주소</a>&gt;"가 "< 주소 >"로
        # 벌어져 주소를 잃었다(2026-12-05).
        return parse_header("\n".join(_header_lines(attr)))
    if not _is_header_block(tag):
        return QuoteHeader(raw="")
    return parse_header("\n".join(_header_lines(tag)))


def _header_with_preceding_sender(marker: Tag) -> tuple[Tag, QuoteHeader] | None:
    """보낸 사람 문단과 나머지 Outlook 머리글이 표시 요소 앞뒤로 갈린 경우를 읽는다."""
    if marker.name != "div" or not _is_outlook_reply_marker(marker):
        return None
    previous = next((s for s in marker.previous_siblings if isinstance(s, Tag) or str(s).strip()), None)
    if not isinstance(previous, Tag) or previous.name != "p":
        return None
    sender = _header_lines(previous)
    if len(sender) != 1 or header_field(sender[0]) != "from":
        return None

    lines = _header_lines(marker)
    if not lines or header_field(lines[0]) != "sent" or any(header_field(line) == "from" for line in lines):
        return None
    found = leading_header("\n".join(sender + lines))
    if found is None:
        return None
    header, remaining = found
    if remaining or header.sent_local is None or not (header.sender_name or header.sender_address):
        return None
    return previous, header


def _header_lines(tag: Tag) -> list[str]:
    # inline span/b 경계를 줄로 바꾸면 "(<span>공지</span>)"가 "("에서 잘린다.
    header = BeautifulSoup(str(tag), "lxml")
    # 원문 글자 안의 줄바꿈은 브라우저처럼 공백이다. Outlook은 원문을 일정 길이에서 끊어 저장해
    # 끊긴 자리가 "받는\n사람:"처럼 항목 이름 안이면 해당 항목을 읽지 못한다.
    for text in header.find_all(string=_LINE_BREAK_RE):
        text.replace_with(_LINE_BREAK_RE.sub(" ", text))
    for br in header.find_all("br"):
        br.replace_with("\n")
    for block in header.find_all(["p", "div", "tr", "td"]):
        block.append("\n")
    # 줄바꿈 없는 공백(&nbsp;)과 이어진 공백은 Markdown 변환처럼 공백 하나다. Outlook은 "보낸&nbsp;사람:"처럼
    # 항목 이름 사이에 넣기도 한다. 보낸 사람·받는 사람을 읽고 제목을 비교할 때 공백을 줄인다.
    return [line for raw in header.get_text().splitlines() if (line := " ".join(raw.split()))]


_WEB_URL = re.compile(r"https?://[^\s<>()\"']+", re.I)


class _Converter(TableConverter):
    def __init__(self, image_ref: Callable[[str], str | None], **options: Any) -> None:
        super().__init__(**options)
        self._image_ref = image_ref

    def convert_img(self, el: Tag, text: str, parent_tags: set[str]) -> str:
        src = el.get("src") or ""
        ref = self._image_ref(src if isinstance(src, str) else "")
        return f"![이미지](img:{ref})" if ref else ""

    def convert_a(self, el: Tag, text: str, parent_tags: set[str]) -> str:
        """`글자 (주소)` 평문으로 남긴다. Markdown 링크는 만들지 않는다(수집과 정규화 설계 2절)."""
        href = el.get("href")
        url = href.strip() if isinstance(href, str) else ""
        if not _WEB_URL.fullmatch(url):
            return text
        label = text.strip()
        if not label or label.rstrip("/") == url.rstrip("/"):
            return text.replace(label, url) if label else url
        return f"{text} ({url})"


def markdown_of(node: Tag | BeautifulSoup, image_ref: Callable[[str], str | None]) -> str:
    md = _Converter(image_ref, heading_style="ATX", bullets="-", strip=["span", "font"]).convert_soup(node)
    md = md.replace("\xa0", " ")
    md = re.sub(r"[ \t]+\n", "\n", md)
    md = re.sub(r"\n{3,}", "\n\n", md)
    return md.strip()


def segments_of_text(text: str) -> list[Segment]:
    return split_text(text)


def _split_at(part: BeautifulSoup, node: Tag) -> BeautifulSoup:
    """part를 node 앞(part에 남김)과 node부터 뒤(새 문서)로 나눈다.

    앞쪽은 node와 그 뒤 형제(조상마다)를 지운 것, 뒤쪽은 node 앞 형제를 지운 것과 같다. 조상은 속성만
    복제하고 내용은 옮긴다. 인용 표시마다 문서 전체를 복사하면 긴 회신 사슬에서 제곱으로 느려졌다.
    """
    rest = BeautifulSoup("", "lxml")
    cur: Tag = node
    built: Tag = node
    while True:
        parent = cur.parent
        if parent is None:
            raise LookupError("인용 표시가 문서에 붙어 있지 않다")
        after = list(cur.next_siblings)
        target: Tag = rest if parent.name == "[document]" else parent.copy_self()
        target.append(built)  # 첫 단계에서는 node 자신을 옮긴다
        for sib in after:
            target.append(sib)
        if parent.name == "[document]":
            return rest
        built, cur = target, parent


def split_html(html: str, to_markdown: Callable[[Tag | BeautifulSoup], str]) -> list[Segment]:
    soup = clean(html)
    markers = _quote_boundaries(soup)
    if not markers:
        # 표시 요소가 없어도 글자로 남은 인용(한 줄 머리글 + blockquote, 구분선·머리 블록)은 나눈다
        return split_text(to_markdown(soup), bare_gt_quotes=False)
    preceding_senders = [_header_with_preceding_sender(marker) for marker in markers]
    for i, m in enumerate(markers):
        m[_MARK] = str(i)
    segments: list[Segment] = []
    part = soup
    for k in range(len(markers) + 1):
        rest = None
        if k < len(markers):
            prefix = preceding_senders[k]
            rest = _split_at(part, prefix[0] if prefix else markers[k])
        if k == 0:
            segments.extend(split_text(to_markdown(part), bare_gt_quotes=False))
        else:
            head = markers[k - 1]
            raw_html = str(part)
            if prefix := preceding_senders[k - 1]:
                sender_paragraph, header = prefix
                sender_paragraph.extract()
            else:
                header = _header_of(head)
            if (attr := _gmail_attr(head)) is not None:
                attr.extract()
            elif _is_header_block(head):
                head.extract()
            text = to_markdown(part)
            if header.raw and _is_header_block(head) and (more := continue_header(header, text)) is not None:
                # 표시 요소가 머리 블록 일부만 감싸고 나머지 머리 줄이 바로 뒤에 이어지는 Outlook HTML
                header, text = more
            elif not header.raw and (found := leading_header(text)) is not None:
                # Apple Mail `blockquote type=cite` 맨 앞의 "전달된 메일:" + 머리 블록
                header, text = found
            segments.append(Segment("quote", text, header, raw_html))
        if rest is not None:
            part = rest
    return split_nested(attach_wrote_lines(segments), bare_gt_quotes=False)
