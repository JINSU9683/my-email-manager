"""본문 추출 빠른 경로가 기존 라이브러리(compressed_rtf, RTFDE)와 같은 결과를 내는지 본다.

회사 PC 시험에서 정규화가 10통에 약 1분 걸렸다. 원인은 RTFDE(범용 문법 파서)와 순수 파이썬 압축 풀기였다.
빠른 경로는 결과가 같아야 하므로 기준 라이브러리 출력과 직접 비교한다(샘플 216통 비교는 개발 중에 확인).
"""

from __future__ import annotations

import random
import time

import compressed_rtf  # type: ignore[import-untyped]
import pytest

from mailmgr.features.ingestion import rtf_fast
from mailmgr.features.ingestion.body import _as_str, _CachedDeEncapsulator, _from_rtf
from mailmgr.features.ingestion.html import markdown_of, split_html


def _rtfde(rtf: bytes) -> str:
    de = _CachedDeEncapsulator(rtf)
    de.deencapsulate()
    return _as_str(de.html)


HEADER = (
    rb"{\rtf1\ansi\ansicpg949\fromhtml1 \fbidis \deff0{\fonttbl{\f0\fswiss\fcharset0 Arial;}"
    rb"{\f1\fmodern Courier New;}{\f4\fnil\fcharset129 \'b8\'bc\'c0\'ba \'b0\'ed\'b5\'f1;}}"
    rb"{\colortbl\red0\green0\blue0;\red5\green99\blue193;}"
    rb"\uc1\pard\plain\deftab360 \f0\fs24 "
)

CASES = [
    # 태그·글자·단락
    rb"{\*\htmltag19 <html>}{\*\htmltag34 <body>}\htmlrtf {\htmlrtf0 Hello\par world\tab end}\htmlrtf0 "
    rb"{\*\htmltag50 </body>}{\*\htmltag27 </html>}}",
    # 한국어 cp949 16진(글꼴 fcharset129), 묶음 안에서만 바뀌는 글꼴
    rb"{\*\htmltag64 <p>}{\f4 \'c8\'ab\'b1\'e6\'b5\'bf \'b4\'d4}\htmlrtf\par\htmlrtf0 {\*\htmltag72 </p>}}",
    # 짝이 잘린 CP949 바이트는 표시된 글꼴의 대체 문자로 읽는다.
    rb"{\*\htmltag64 <p>}{\f4 \'c7}{\*\htmltag72 </p>}}",
    # 유니코드와 대체 글자(uc1·uc2), 서로게이트 쌍, 줄바꿈 없는 공백
    rb"{\*\htmltag64 <p>}caf\u233?\u-10179?\u-8704?"
    rb"{\uc2 \u54620\'c7\'d1\u44544\'b1\'db} 1\u160?2\htmlrtf0 {\*\htmltag72 </p>}}",
    # 중첩된 htmlrtf와 묶음 범위 복원, 제어 기호
    rb"\htmlrtf {\htmlrtf0 a\{b\}c\\d\~e\_f\-g\|h\"i}"
    rb" hidden {\b bold}\htmlrtf0  shown {\*\htmltag84 &nbsp;}}",
    # 숨김 대상: 다른 \* 대상, mhtmltag, 날 줄바꿈
    rb'{\*\generator Riched20;}{\*\mhtmltag84 <img src="x">}'
    rb'{\*\htmltag84 <img src="cid:a">}'
    b"\r\nline\r\n{\\*\\htmltag84 <br>}}",
    # 따옴표·글머리 기호 제어어
    rb"\lquote q\rquote \ldblquote d\rdblquote \bullet \endash \emdash\line x}",
]


@pytest.mark.parametrize("body", CASES)
def test_deencapsulate_matches_rtfde(body: bytes) -> None:
    rtf = HEADER + body
    assert rtf_fast.deencapsulate_html(rtf) == _rtfde(rtf)


def test_binary_data_falls_back_to_rtfde() -> None:
    rtf = HEADER + rb"{\*\htmltag64 <p>}{\*\objdata \bin4 ab}x}{\*\htmltag72 </p>}}"
    with pytest.raises(rtf_fast.Unsupported):
        rtf_fast.deencapsulate_html(rtf)


@pytest.mark.parametrize("seed", range(6))
def test_decompress_matches_library(seed: int) -> None:
    rng = random.Random(seed)  # noqa: S311 - 시험 데이터 생성
    words = [b"{\\rtf1", b"\\par ", b"<div>", b"\\'b0\\'a1", b"hello ", b"}", bytes([rng.randrange(256)])]
    data = b"".join(rng.choice(words) for _ in range(rng.randrange(1, 5000)))
    packed = compressed_rtf.compress(data, compressed=True)
    assert rtf_fast.decompress(packed) == compressed_rtf.decompress(packed) == data
    assert rtf_fast.decompress(compressed_rtf.compress(data, compressed=False)) == data


def test_corrupt_crc_is_rejected_and_body_falls_back() -> None:
    packed = bytearray(compressed_rtf.compress(HEADER + CASES[0], compressed=True))
    packed[12] ^= 0xFF
    with pytest.raises(ValueError):
        rtf_fast.decompress(bytes(packed))
    assert _from_rtf(bytes(packed)) is None  # 라이브러리도 거부하면 텍스트 본문으로 넘어간다


def test_body_uses_fast_path_with_same_html() -> None:
    rtf = HEADER + CASES[1]
    body = _from_rtf(compressed_rtf.compress(rtf, compressed=True))
    assert body is not None and body.source == "rtf_html"
    assert body.html == _rtfde(rtf)


@pytest.mark.timing
def test_long_reply_chain_splits_in_linear_time() -> None:
    # 회신이 150번 이어진 긴 메일. 인용 표시마다 문서 전체를 복사하면 수십 초 걸렸다.
    block = (
        '<div style="border:none;border-top:solid #E1E1E1 1.0pt"><p><b>From:</b> A {n}<br>'
        "<b>Sent:</b> Monday, March 2, 2026 9:00 AM<br><b>Subject:</b> RE: 점검 {n}</p></div>"
        "<p>" + "본문 내용 " * 100 + "{n}</p>"
    )
    html = "<html><body><p>새 본문</p>" + "".join(block.format(n=n) for n in range(150)) + "</body></html>"
    started = time.perf_counter()
    segments = split_html(html, lambda node: markdown_of(node, lambda src: None))
    assert time.perf_counter() - started < 10
    assert [s.kind for s in segments] == ["new"] + ["quote"] * 150
    assert segments[0].text == "새 본문"
    assert segments[150].text.endswith("149")
    headers = [s.header.subject if s.header else None for s in segments[1:]]
    assert headers == [f"RE: 점검 {n}" for n in range(150)]
