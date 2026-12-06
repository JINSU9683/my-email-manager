"""파싱 실패 진단 파일의 원문 발췌: 실패 지점 앞 500자와 실패 지점부터 1000자(2026-12-02 사용자 결정).

화면에서 원본 HTML을 복사하면 긴 줄이 잘릴 수 있어 실패 지점 주변을 따로 발췌한다.
"""

from __future__ import annotations

from mailmgr.features.ingestion.body import Body
from mailmgr.features.ingestion.domain.quote_boundary import split_text
from mailmgr.features.ingestion.domain.quotes import Segment
from mailmgr.features.ingestion.excerpt import quote_excerpt
from mailmgr.features.ingestion.html import markdown_of, marker_offsets, split_html


def split(html: str) -> list[Segment]:
    return split_html(html, lambda node: markdown_of(node, lambda src: None))


def quotes(segments: list[Segment]) -> list[Segment]:
    return [s for s in segments if s.kind == "quote"]


FILLER = "<p>" + "가" * 700 + "</p>"
MARKER = '<div id="divRplyFwdMsg" dir="ltr">'
FIRST = (
    f"{MARKER}<b>보낸 사람:</b> 김예시 &lt;example.kim@x.example&gt;<br>"
    "<b>보낸 날짜:</b> Monday, 29 November 2027 10:24:36<br>"
    "<b>받는 사람:</b> 예시실 &lt;quality@x.example&gt;<br><b>제목:</b> 전달: 보고</div>"
)
SECOND = f"{MARKER}<b>보낸 사람:</b> 홍길동\n&lt;sender@x.example&gt;</div>"


def test_marker_offsets_point_at_marker_start_tags_with_crlf() -> None:
    parts = ["<html>", "<body>", FILLER, "<hr>", FIRST, "<p>본문</p>", SECOND, "<p>원문</p></body></html>"]
    html = "\r\n".join(parts)
    offsets = marker_offsets(html)
    first = html.index(MARKER)
    assert offsets == [first, html.index(MARKER, first + 1)]


def test_marker_quote_excerpt_is_500_before_and_1000_from_marker() -> None:
    html = f"<html><body>{FILLER}<hr>{FIRST}<p>{'나' * 1200}</p>{SECOND}<p>원문</p></body></html>"
    segments = split(html)
    target = quotes(segments)[1]
    excerpt = quote_excerpt(Body("html", html=html), segments, target)
    point = html.index(MARKER, html.index(MARKER) + 1)
    assert excerpt["kind"] == "html"
    assert excerpt["how"] == "marker"
    assert excerpt["point"] == point
    assert excerpt["length"] == len(html)
    assert excerpt["before"] == html[point - 500 : point]
    assert excerpt["after"] == html[point : point + 1000]
    assert excerpt["after"].startswith(SECOND)


def test_excerpt_near_document_edges_is_shorter() -> None:
    html = f"<p>짧음</p>{SECOND}<p>원문</p>"
    segments = split(html)
    excerpt = quote_excerpt(Body("html", html=html), segments, quotes(segments)[0])
    assert excerpt["before"] == "<p>짧음</p>"
    assert excerpt["after"] == html[len("<p>짧음</p>") :]


def test_text_quote_inside_marker_quote_is_found_by_its_header_words() -> None:
    # 표시 요소로 자른 인용 안에 글자로 남은 인용의 인용:
    # 머리글의 긴 낱말이 원문에 나오는 자리가 실패 지점이다.
    nested = (
        "<p>-----Original Message-----<br>From: 김 &lt;nested.sender@x.example&gt;<br>"
        "Sent: Friday, November 27, 2026 5:01 PM<br>To: 이 &lt;to@x.example&gt;<br>Subject: 원래 제목</p>"
    )
    html = f"<html><body>{FILLER}<hr>{FIRST}<p>{'다' * 800}</p>{nested}<p>가장 안쪽 본문</p></body></html>"
    segments = split(html)
    target = quotes(segments)[1]
    assert target.header is not None and target.header.sender_address == "nested.sender@x.example"
    excerpt = quote_excerpt(Body("html", html=html), segments, target)
    assert excerpt["how"] == "anchor"
    assert excerpt["point"] == html.index("nested.sender@x.example")
    assert "-----Original Message-----" in excerpt["before"]


def test_plain_text_body_is_searched_in_extracted_text() -> None:
    lines = ["답장 본문", "", "-----Original Message-----", "From: 김 <plain.sender@x.example>"]
    lines += ["Sent: 2026-11-27 17:01", "To: 이 <to@x.example>", "Subject: 제목", "", "원래 본문"]
    text = "\n".join(lines)
    segments = split_text(text)
    excerpt = quote_excerpt(Body("plain", text=text), segments, quotes(segments)[0])
    assert excerpt["kind"] == "text"
    assert excerpt["how"] == "anchor"
    assert excerpt["point"] == text.index("plain.sender@x.example")
    assert excerpt["before"] == text[: excerpt["point"]]


def test_quote_words_not_in_source_fall_back_to_range_start() -> None:
    text = "답장\n\n> 인용 첫 줄\n> 둘째 줄"
    segments = split_text(text)
    target = quotes(segments)[0]
    moved = Segment(target.kind, "원문에 없는 글자들", target.header, None)
    excerpt = quote_excerpt(Body("plain", text=text), [segments[0], moved], moved)
    assert excerpt["how"] == "range_start"
    assert excerpt["point"] == 0


def test_body_without_html_or_text_has_no_excerpt() -> None:
    segment = Segment("quote", "x")
    assert quote_excerpt(Body("none"), [segment], segment) is None


def test_words_in_head_title_are_not_the_failure_point() -> None:
    # 인용 본문의 낱말이 <title>에 먼저 나와도 실패 지점은 본문에서 찾는다.
    html = (
        "<!DOCTYPE html><html><head><title>Sample Plan(Revision) 배포</title></head>"
        "<body><p>검토 요청</p><p>&gt; Sample Plan(Revision) 배포 안내</p></body></html>"
    )
    segments = split_text("검토 요청\n\n> Sample Plan(Revision) 배포 안내")
    excerpt = quote_excerpt(Body("html", html=html), segments, quotes(segments)[0])
    assert excerpt["how"] == "anchor"
    assert excerpt["point"] == html.index("Revision", html.index("<body"))
