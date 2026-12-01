"""압축 RTF 풀기와 RTF 캡슐화 HTML 꺼내기의 빠른 경로(수집 설계 문서 "본문 추출").

RTFDE는 범용 문법 파서(lark)로 RTF 전체를 트리로 만든 뒤 여러 번 변환해, 긴 회사 메일에서 한 통에
수 초가 걸렸다(회사 PC 시험: 정규화 10통에 약 1분). 여기서는 [MS-OXRTFEX]의 규칙대로 토큰을 한 번만
훑는다. 결과는 RTFDE와 같은 HTML이어야 하며(샘플 전체 비교 시험), 모르는 구조를 만나면 None을 돌려
호출자가 RTFDE로 넘어가게 한다.
"""

from __future__ import annotations

import re
import struct
import zlib

from mailmgr.features.ingestion.domain.props import (
    codec_for_codepage,
    decode_mail_text,
    is_western_codec,
    recover_korean_text,
)

_INIT_DICT = (
    b"{\\rtf1\\ansi\\mac\\deff0\\deftab720{\\fonttbl;}{\\f0\\fnil \\froman \\fswiss \\fmodern \\fscript "
    b"\\fdecor MS Sans SerifSymbolArialTimes New RomanCourier{\\colortbl\\red0\\green0\\blue0\r\n\\par "
    b"\\pard\\plain\\f0\\fs20\\b\\i\\u\\tab\\tx"
)
_DICT = 4096
_COMPRESSED = b"LZFu"
_UNCOMPRESSED = b"MELA"


def decompress(data: bytes) -> bytes:
    """[MS-OXRTFCP] 압축 RTF를 푼다. 출력 전체를 하나의 버퍼로 두고 사전 참조를 절대 위치로 바꿔 자른다."""
    if len(data) < 16:
        raise ValueError("압축 RTF가 너무 짧다")
    comp_size, raw_size = struct.unpack_from("<II", data, 0)
    kind = data[8:12]
    crc = struct.unpack_from("<I", data, 12)[0]
    body = data[16 : 4 + comp_size]
    if kind == _UNCOMPRESSED:
        return bytes(body[:raw_size])
    if kind != _COMPRESSED:
        raise ValueError("알 수 없는 압축 RTF 형식")
    # 문서의 CRC는 초기값 0, 마지막 반전 없음: zlib 표준 CRC-32와 이렇게 이어진다.
    if (zlib.crc32(body, 0xFFFFFFFF) ^ 0xFFFFFFFF) != crc:
        raise ValueError("압축 RTF CRC가 맞지 않는다")
    buf = bytearray(_INIT_DICT)
    start = len(_INIT_DICT)  # 사전 쓰기 위치 207 = 출력 버퍼의 절대 위치 207
    pos, end = 0, len(body)
    while pos < end:
        control = body[pos]
        pos += 1
        if control == 0 and pos + 8 <= end:  # 글자 8개가 그대로 이어지는 가장 흔한 경우
            buf += body[pos : pos + 8]
            pos += 8
            continue
        for bit in range(8):
            if pos >= end:
                break
            if control >> bit & 1:
                if pos + 2 > end:
                    pos = end
                    break
                token = body[pos] << 8 | body[pos + 1]
                pos += 2
                offset, length = token >> 4, (token & 0xF) + 2
                here = len(buf)
                if offset == here % _DICT:
                    return bytes(buf[start:])
                back = (here - offset) % _DICT or _DICT
                src = here - back
                if src >= 0 and src + length <= here:
                    buf += buf[src : src + length]
                else:
                    for i in range(length):
                        s = src + i
                        buf.append(buf[s] if s >= 0 else 0x20)  # 아직 안 쓴 사전 칸은 공백
            else:
                buf.append(body[pos])
                pos += 1
    return bytes(buf[start:])


# --- 캡슐화 HTML ---------------------------------------------------------------------------

_TOKEN = re.compile(
    rb"\\([a-zA-Z]{1,32})(-?\d{1,10})? ?"  # 1,2 제어어와 인수(뒤 공백 하나는 구분자)
    rb"|\\'([0-9a-fA-F]{2})"  # 3 16진 바이트
    rb"|\\([^a-zA-Z'\r\n])"  # 4 제어 기호
    rb"|([{}])"  # 5 묶음
    rb"|[\r\n]+"  # 날 줄바꿈은 내용이 아니다
    rb"|([^\\{}\r\n]+)"  # 6 글자
    rb"|(\\)"  # 7 짝 없는 역슬래시
)
_WORDS = {
    b"par": "\n",
    b"tab": "\t",
    b"line": "\n",
    b"lquote": "\u2018",
    b"rquote": "\u2019",
    b"ldblquote": "\u201c",
    b"rdblquote": "\u201d",
    b"bullet": "\u2022",
    b"endash": "\u2013",
    b"emdash": "\u2014",
}
# RTFDE와 같은 대응(\- 와 \_ 대응은 RTFDE를 그대로 따른다). \{ \} \\ 는 RTFDE처럼 16진 바이트로 다룬다.
_SYMBOLS = {b"~": "\u00a0", b"_": "\u00ad", b"-": "\u2027", b"|": "", b":": ""}
_ESCAPED = {b"{": 0x7B, b"}": 0x7D, b"\\": 0x5C}
_CHARSETS = {
    0: 1252, 128: 932, 129: 949, 134: 936, 136: 950, 161: 1253, 162: 1254,
    177: 1255, 178: 1256, 186: 1257, 204: 1251, 222: 874, 238: 1250,
}  # fmt: skip
_HIDDEN = {b"fonttbl", b"colortbl", b"context"}


class Unsupported(Exception):
    """빠른 경로가 다루지 않는 구조. 호출자는 RTFDE로 넘어간다."""


def _font_table(rtf: bytes, default_codec: str = "cp1252") -> dict[int, str]:
    m = re.search(rb"\{\\fonttbl", rtf[:65536])
    if m is None:
        return {}
    depth, i = 0, m.start()
    while i < len(rtf):
        c = rtf[i]
        if c == 0x5C:
            i += 2
            continue
        if c == 0x7B:
            depth += 1
        elif c == 0x7D:
            depth -= 1
            if depth == 0:
                break
        i += 1
    table: dict[int, str] = {}
    for font in re.finditer(rb"\{([^{}]*)\}", rtf[m.start() + 1 : i]):
        text = font.group(1)
        num = re.search(rb"\\f(\d+)", text)
        if num is None:
            continue
        page = None
        cs = re.search(rb"\\fcharset(\d+)", text)
        if cs is not None:
            page = _CHARSETS.get(int(cs.group(1)))
        if page is None:
            cpg = re.search(rb"\\cpg(\d+)", text)
            if cpg is not None:
                page = int(cpg.group(1))
        table[int(num.group(1))] = codec_for_codepage(page, default=default_codec)
    return table


_PURE_HIDDEN = _HIDDEN | {b"pict", b"stylesheet", b"info", b"object", b"header", b"footer"}
_RTF_TEXT_ESCAPES = str.maketrans({"\\": r"\\", "{": r"\{", "}": r"\}", "\r": r"\u13 ", "\n": r"\u10 "})


def repair_hex_text(rtf: bytes, default_codec: str) -> str:
    """순수 RTF의 잘못 표시된 16진 텍스트만 고쳐 두 렌더러가 읽을 문자열을 만든다."""
    if rb"\'" not in rtf:
        return rtf.decode("latin-1")
    fonts = {font: is_western_codec(codec) for font, codec in _font_table(rtf, default_codec).items()}
    default_western = is_western_codec(default_codec)
    if not default_western and not any(fonts.values()):
        return rtf.decode("latin-1")

    western, uc, hidden = default_western, 1, False
    stack: list[tuple[bool, int, bool]] = []
    skip = written = start = end = 0
    hexes = bytearray()
    out: list[str] = []

    def flush() -> None:
        nonlocal written
        if hexes:
            if recovered := recover_korean_text(bytes(hexes)):
                out.append(rtf[written:start].decode("latin-1"))
                out.append(r"{\uc0 " + recovered.translate(_RTF_TEXT_ESCAPES) + "}")
                written = end
            hexes.clear()

    for token in _TOKEN.finditer(rtf):
        word, arg, hex_byte, symbol, brace, text, _ = token.groups()
        if hex_byte is not None:
            if skip:
                skip -= 1
            elif western and not hidden:
                if not hexes:
                    start = token.start()
                hexes.append(int(hex_byte, 16))
                end = token.end()
            continue
        flush()
        if brace == b"{":
            stack.append((western, uc, hidden))
            skip = 0
        elif brace == b"}" and stack:
            western, uc, hidden = stack.pop()
            skip = 0
        elif symbol == b"*" or word in _PURE_HIDDEN:
            hidden = True
        elif word is not None:
            skip = uc if word == b"u" else 0
            if word == b"f" and arg is not None:
                western = fonts.get(int(arg), default_western)
            elif word == b"uc" and arg is not None:
                uc = int(arg)
        elif skip and (text is not None or symbol is not None):
            skip = max(0, skip - (len(text) if text is not None else 1))
    flush()
    out.append(rtf[written:].decode("latin-1"))
    return "".join(out)


def deencapsulate_html(rtf: bytes) -> str:
    """`\\fromhtml` RTF에서 원래 HTML을 꺼낸다. 모르는 구조면 Unsupported."""
    if b"\\bin" in rtf:
        raise Unsupported("이진 데이터")
    fonts = _font_table(rtf)
    deff = re.search(rb"\\deff(\d+)", rtf[:2048])
    out: list[str] = []
    # 묶음 상태: (htmlrtf, 글꼴 코덱, uc, 숨김)
    htmlrtf, codec, uc, hidden = (
        False,
        fonts.get(int(deff.group(1)), "cp1252") if deff else "cp1252",
        1,
        False,
    )
    stack: list[tuple[bool, str, int, bool]] = []
    skip = 0  # \uN 뒤에 건너뛸 대체 글자 수
    hexbuf = bytearray()
    pending_high: int | None = None
    tokens = _TOKEN.finditer(rtf)
    lookahead: list[re.Match[bytes]] = []

    def flush() -> None:
        if hexbuf:
            if not htmlrtf and not hidden:
                out.append(decode_mail_text(bytes(hexbuf), codec, fallback_codecs=()))
            hexbuf.clear()

    def emit(text: str) -> None:
        if not htmlrtf and not hidden:
            out.append(text)

    def next_token() -> re.Match[bytes] | None:
        if lookahead:
            return lookahead.pop()
        return next(tokens, None)

    while (m := next_token()) is not None:
        word, symbol, brace, text = m.group(1), m.group(4), m.group(5), m.group(6)
        if m.group(3) is not None or symbol in _ESCAPED:
            if skip:
                skip -= 1
                continue
            hexbuf.append(int(m.group(3), 16) if m.group(3) is not None else _ESCAPED[symbol])
            continue
        if m.group(7) is not None:
            raise Unsupported("짝 없는 역슬래시")
        if word is None and symbol is None and brace is None and text is None:
            continue  # 날 줄바꿈: 16진 묶음도 끊지 않는다
        flush()
        if brace == b"{":
            stack.append((htmlrtf, codec, uc, hidden))
            if hidden:
                continue
            # 묶음 종류: \*\htmltag는 보이고, 다른 \* 대상과 \fonttbl·\colortbl·\context는 숨긴다.
            peek = next_token()
            if peek is not None and peek.group(4) == b"*":
                nxt = next_token()
                if nxt is None or nxt.group(1) not in (b"htmltag",):
                    hidden = True
                if nxt is not None:
                    lookahead.append(nxt)
            elif peek is not None and peek.group(1) in _HIDDEN:
                hidden = True
            if peek is not None:
                lookahead.append(peek)
            continue
        if brace == b"}":
            if not stack:
                break
            htmlrtf, codec, uc, hidden = stack.pop()
            skip = 0
            continue
        if word is not None:
            arg = m.group(2)
            if word == b"htmlrtf":
                htmlrtf = arg != b"0"
            elif word == b"f" and arg is not None:
                codec = fonts.get(int(arg), "cp1252")
            elif word == b"uc" and arg is not None:
                uc = int(arg)
            elif word == b"u" and arg is not None:
                n = int(arg)
                n = n + 65536 if n < 0 else n
                if 0xD800 <= n <= 0xDBFF:
                    pending_high = n
                elif 0xDC00 <= n <= 0xDFFF and pending_high is not None:
                    emit(chr(0x10000 + ((pending_high - 0xD800) << 10) + (n - 0xDC00)))
                    pending_high = None
                else:
                    emit(chr(n))
                skip = uc
            elif word in _WORDS:
                emit(_WORDS[word])
            elif word in (b"htmltag", b"mhtmltag"):
                pass
            continue
        if symbol is not None:
            if skip and symbol not in (b"*",):
                skip -= 1
                continue
            if symbol != b"*":
                # 모르는 제어 기호는 RTFDE처럼 역슬래시와 함께 글자로 남긴다
                emit(_SYMBOLS.get(symbol, "\\" + symbol.decode("latin-1")))
            continue
        if text is not None:
            if skip:
                stripped = text.lstrip()
                if not stripped:
                    continue
                cut = min(skip, len(stripped))
                skip -= cut
                text = stripped[cut:]
                if not text:
                    continue
            emit(text.decode("utf-8", errors="replace"))
    flush()
    # RTFDE는 HTML 결과의 줄바꿈 없는 공백을 엔터티로 바꾼다.
    return "".join(out).replace("\xa0", "&nbsp;")
