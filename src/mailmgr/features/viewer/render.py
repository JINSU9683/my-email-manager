"""HTML 허용 목록 정리와 본문 변환. 네트워크·파일 접근은 하지 않는다."""

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from urllib.parse import unquote, urlsplit

import nh3
from bs4 import BeautifulSoup

from mailmgr.core.ports import MailBody
from mailmgr.features.viewer.rtf import rtf_html

TAGS = {
    "a",
    "abbr",
    "b",
    "blockquote",
    "br",
    "caption",
    "center",
    "code",
    "col",
    "colgroup",
    "dd",
    "del",
    "div",
    "dl",
    "dt",
    "em",
    "font",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "hr",
    "i",
    "img",
    "li",
    "ol",
    "p",
    "pre",
    "s",
    "small",
    "span",
    "strike",
    "strong",
    "style",
    "sub",
    "sup",
    "table",
    "tbody",
    "td",
    "tfoot",
    "th",
    "thead",
    "tr",
    "u",
    "ul",
}
ATTRS = {
    "*": {"style", "class", "id", "title", "lang", "dir", "width", "height", "align", "valign", "bgcolor"},
    "a": {"href", "target", "rel"},
    "img": {"src", "alt"},
    "table": {"border", "cellpadding", "cellspacing"},
    "td": {"colspan", "rowspan"},
    "th": {"colspan", "rowspan", "scope"},
    "col": {"span"},
    "font": {"face", "size", "color"},
    "ol": {"start", "type"},
    "li": {"value"},
}


@dataclass(frozen=True)
class RenderedBody:
    html: str
    external_images: int
    text: str


def safe_css(css: str, refs: dict[str, str] | None = None) -> str:
    # CSS escapes/comments can disguise url/@import. Keeping no escaped CSS also prevents those bypasses.
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    if "\\" in css or "<" in css:
        return ""
    css = re.sub(r"@import\b[^;{}]*(?:;|$)", "", css, flags=re.I)
    local_refs = refs or {}

    def local_url(match: re.Match[str]) -> str:
        src = match[1].strip().strip("\"'")
        key = "cid:" + unquote(src[4:]).strip("<>").lower() if src.lower().startswith("cid:") else src
        mapped = local_refs.get(key)
        if mapped:
            return f'url("{mapped}")'
        if re.fullmatch(r"data:(?:image/(?:png|jpeg|gif|webp)|font/[\w-]+);base64,[a-zA-Z0-9+/=]+", src):
            return f'url("{src}")'
        return "none"

    css = re.sub(r"url\s*\(([^)]*)\)", local_url, css, flags=re.I)
    return re.sub(r"(?:expression|behavior|-moz-binding)\s*:[^;}]*", "", css, flags=re.I)


# 본문 기본 글꼴. 정하지 않으면 Windows 브라우저가 굴림 계열을 써서 자간이 넓고 읽기 어렵다.
# Outlook의 한글 기본 글꼴(맑은 고딕)에 맞춘다.
# 웹 글꼴은 CSP(font-src 없음)로 받지 않으므로 설치된 글꼴만 쓴다.
# HTML 메일이 요소에 직접 정한 글꼴·크기는 그대로 두도록 body 기본값만 정한다.
BODY_STYLE = (
    "<style>body{margin:12px 14px;"
    "font-family:'Malgun Gothic','맑은 고딕','Apple SD Gothic Neo',system-ui,sans-serif}</style>"
)


def text_html(text: str) -> str:
    parts = re.split(r"(https?://[^\s<>]+)", text)
    return (
        '<div style="white-space:pre-wrap;line-height:1.6">'
        + "".join(
            f'<a href="{html.escape(p, quote=True)}">{html.escape(p)}</a>' if i % 2 else html.escape(p)
            for i, p in enumerate(parts)
        )
        + "</div>"
    )


def markdown_html(text: str) -> str:
    """복원된 메일의 정규화 Markdown(단락·목록·표·기본 서식)을 변환한다."""

    def inline(value: str) -> str:
        value = html.escape(value)
        value = re.sub(r"!\[([^\]]*)\]\((img:[a-f0-9]{64})\)", r'<img src="\2" alt="\1">', value)
        value = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", value)
        value = re.sub(r"`([^`]+)`", r"<code>\1</code>", value)
        value = re.sub(r"(?<!!)\[([^\]]+)\]\((https?://[^)]+)\)", r'<a href="\2">\1</a>', value)
        return value

    out: list[str] = []
    table = False
    for line in text.splitlines():
        if line.lstrip().startswith("|"):
            if re.fullmatch(r"[\s|:\-]+", line):
                continue
            if not table:
                out.append("<table>")
                table = True
            out.append(
                "<tr>"
                + "".join(f"<td>{inline(c.strip())}</td>" for c in line.strip().strip("|").split("|"))
                + "</tr>"
            )
        else:
            if table:
                out.append("</table>")
                table = False
            heading = re.match(r"^(#{1,6})\s+(.*)", line)
            if heading:
                level = len(heading[1])
                out.append(f"<h{level}>{inline(heading[2])}</h{level}>")
            elif line:
                out.append(f'<div style="white-space:pre-wrap">{inline(line)}</div>')
            else:
                out.append("<br>")
    if table:
        out.append("</table>")
    return "".join(out)


def render_body(
    body: MailBody, mail_id: int, *, base_url: str | None = None, external: bool = True
) -> RenderedBody:
    base = base_url or f"/api/mails/{mail_id}"
    if body.source in {"html", "rtf_html"}:
        raw = body.content
    elif body.source == "rtf_pure":
        raw = rtf_html(
            body.content,
            body.charset or "cp949",
            {
                image.pict_index: f"{base}/images/{image.blob_hash}"
                for image in body.images
                if image.pict_index is not None
            },
        )
    elif body.source == "markdown":
        raw = markdown_html(body.content)
    else:
        raw = text_html(body.content)
    soup = BeautifulSoup(raw, "lxml")
    if soup.body:
        # nh3가 문서 껍질을 지울 때 본문 전체의 글꼴·색·방향까지 잃지 않게 한다.
        soup.body.name = "div"
    for tag in soup(["script", "iframe", "object", "embed", "form", "base", "meta", "link", "svg", "math"]):
        tag.decompose()
    refs: dict[str, str] = {}
    local_images = set()
    if body.source == "markdown":
        for digest in re.findall(r"!\[[^\]]*\]\(img:([a-f0-9]{64})\)", body.content):
            url = f"{base}/images/{digest}"
            refs["img:" + digest] = url
            local_images.add(url)
    for image in body.images:
        url = f"{base}/images/{image.blob_hash}"
        local_images.add(url)
        if image.content_id:
            refs["cid:" + image.content_id.strip("<>").lower()] = url
        if image.location:
            refs[image.location] = url
    external_count = 0
    for tag in soup.find_all(True):
        if tag.name == "style":
            tag.string = safe_css(tag.get_text(), refs)
        if tag.has_attr("style"):
            tag["style"] = safe_css(str(tag["style"]), refs)
        if tag.name == "a":
            tag["target"], tag["rel"] = "_blank", "noopener noreferrer"
        if tag.name == "img":
            src = str(tag.get("src", "")).strip()
            key = "cid:" + unquote(src[4:]).strip("<>").lower() if src.lower().startswith("cid:") else src
            src = refs.get(key, src)
            if src.startswith("//"):
                src = "https:" + src
            try:
                parsed = urlsplit(src)
            except ValueError:
                tag["src"] = ""
                continue
            if parsed.scheme.lower() in {"http", "https"}:
                external_count += 1
                # external=1 허용도 HTTPS에 한정한다.
                if parsed.scheme.lower() != "https" or not external:
                    src = ""
            elif src not in local_images and not re.match(
                r"^data:image/(?:png|jpeg|gif|webp|bmp);base64,", src, re.I
            ):
                src = ""
            tag["src"] = src
    safe = nh3.clean(
        str(soup),
        tags=TAGS,
        attributes=ATTRS,
        clean_content_tags={"script", "iframe", "object", "embed", "form"},
        url_schemes={"https", "http", "mailto", "data"},
        link_rel=None,
        set_tag_attribute_values={"a": {"target": "_blank", "rel": "noopener noreferrer"}},
    )
    text = BeautifulSoup(safe, "lxml").get_text(" ", strip=True)
    document = (
        '<!doctype html><html><head><meta charset="utf-8">'
        + BODY_STYLE
        + "</head><body>"
        + safe
        + "</body></html>"
    )
    return RenderedBody(document, external_count, text)
