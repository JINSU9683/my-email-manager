"""본문 추출: 속성 묶음에서 HTML 또는 텍스트 본문을 꺼낸다(수집 설계 문서 "본문 추출").

순서: HTML 본문 → 압축 RTF(캡슐화 HTML은 빠른 경로 `rtf_fast`, 모르는 구조와 캡슐화 텍스트는 RTFDE)
→ 순수 RTF(striprtf, cp949) → 텍스트 본문.
순수 RTF의 그림(`\\pict`)은 첨부 목록에 없을 수 있으므로 꺼내서 돌려준다(PoC-1).
"""

from __future__ import annotations

import re
from contextlib import suppress
from dataclasses import dataclass, field

import compressed_rtf  # type: ignore[import-untyped]
import RTFDE.text_extraction as _rtfde_text  # type: ignore[import-untyped]
from lark import Lark
from RTFDE.deencapsulate import DeEncapsulator  # type: ignore[import-untyped]
from striprtf.striprtf import rtf_to_text

from mailmgr.core.markdown import md_table
from mailmgr.features.ingestion import rtf_fast
from mailmgr.features.ingestion.domain.props import (
    PR_BODY,
    PR_HTML,
    PR_INTERNET_CPID,
    PR_MESSAGE_CODEPAGE,
    PR_RTF_COMPRESSED,
    PT_STRING8,
    MessageBag,
    codec_for_codepage,
)

# 순수 RTF 그림 자리에 넣는 표시. striprtf 변환 뒤 이미지 자리표시자로 바꾼다.
PICT_TOKEN = "\u2063MAILMGR-PICT-{n}\u2063"  # noqa: S105 - 비밀번호가 아니라 자리표시 문자열
PICT_TOKEN_RE = re.compile("\u2063MAILMGR-PICT-(\\d+)\u2063")


_strict_decode_hex_char = _rtfde_text.decode_hex_char


def _lenient_decode_hex_char(item: bytes, codec: str | None) -> bytes:
    """RTFDE는 `\'hh` 묶음을 엄격하게 디코딩한다. Outlook이 `.msg`로 저장할 때 cp949 두 바이트 글자 사이에서
    묶음이 끊기면 예외가 나 메일 전체를 잃는다(개발 PC COM 시험). 그 글자만 대체 문자로 바꾸고 계속한다."""
    try:
        result: bytes = _strict_decode_hex_char(item, codec)
    except UnicodeDecodeError:
        result = item.decode(codec or "cp1252", errors="replace").encode()
    return result


_rtfde_text.decode_hex_char = _lenient_decode_hex_char


class _CachedDeEncapsulator(DeEncapsulator):  # type: ignore[misc]
    """RTFDE는 메일마다 Lark 문법을 새로 컴파일한다(메일당 수십 ms). 파서를 한 번만 만들어 다시 쓴다."""

    _parser: Lark | None = None

    def parse_rtf(self, rtf: str) -> None:
        if _CachedDeEncapsulator._parser is None:
            _CachedDeEncapsulator._parser = Lark(
                self.grammar, parser="lalr", keep_all_tokens=True, use_bytes=True, propagate_positions=True
            )
        self.parser = _CachedDeEncapsulator._parser
        self.full_tree = self.parser.parse(rtf)


@dataclass
class Body:
    source: str  # html | rtf_html | rtf_text | rtf_pure | plain | none
    html: str | None = None
    text: str | None = None
    picts: list[bytes] = field(default_factory=list)  # 순수 RTF 그림(본문 순서)
    rtf: str | None = None  # 뷰어가 단락·표·최소 서식을 재현할 순수 RTF
    charset: str | None = None


def extract_body(bag: MessageBag) -> Body:
    html = bag.raw(PR_HTML)
    if html:
        codec = codec_for_codepage(bag.integer(PR_INTERNET_CPID), default="utf-8")
        meta = re.search(rb"charset\s*=\s*[\"']?([\w-]+)", html[:8192], re.I)
        if meta:
            from mailmgr.features.ingestion.domain.props import codec_for_charset

            codec = codec_for_charset(meta[1].decode("ascii", errors="ignore"))
        return Body("html", html=_decode(html, codec), charset=codec)
    rtf_raw = bag.raw(PR_RTF_COMPRESSED)
    if rtf_raw:
        body = _from_rtf(rtf_raw)
        if body is not None:
            return body
    plain = bag.text(PR_BODY)
    prop = bag.props.get(PR_BODY)
    plain_codec = codec_for_codepage(
        bag.integer(PR_MESSAGE_CODEPAGE) or bag.integer(PR_INTERNET_CPID), default="utf-8"
    )
    if prop and prop.ptype == PT_STRING8:
        plain = _decode(prop.data, plain_codec).rstrip("\x00")
    if plain:
        return Body("plain", text=plain, charset=plain_codec)
    return Body("none", text="")


def _decode(data: bytes, codec: str) -> str:
    for candidate in dict.fromkeys((codec, "utf-8", "cp949")):
        try:
            return data.decode(candidate)
        except (UnicodeDecodeError, LookupError):
            pass
    return data.decode("cp949", errors="replace")


def _from_rtf(raw: bytes) -> Body | None:
    try:
        rtf = rtf_fast.decompress(raw)
    except Exception:
        try:
            rtf = compressed_rtf.decompress(raw)
        except Exception:  # 압축이 깨졌으면 다음 수단(텍스트 본문)으로 넘어간다
            return None
    head = rtf[:1024]
    if b"\\fromhtml" in head:
        # 빠른 경로가 모르는 구조면 RTFDE로 넘어간다(결과는 RTFDE와 같아야 한다: 샘플 전체 비교 시험).
        with suppress(rtf_fast.Unsupported):
            return Body("rtf_html", html=rtf_fast.deencapsulate_html(rtf))
    if b"\\fromhtml" in head or b"\\fromtext" in head:
        de = _CachedDeEncapsulator(rtf)
        de.deencapsulate()
        if b"\\fromhtml" in head:
            return Body("rtf_html", html=_as_str(de.html))
        return Body("rtf_text", text=_as_str(de.text))
    return _pure_rtf(rtf)


def _as_str(value: str | bytes | None) -> str:
    if value is None:
        return ""
    return value.decode("utf-8", errors="replace") if isinstance(value, bytes) else value


def _pure_rtf(rtf: bytes) -> Body:
    """캡슐화되지 않은 RTF. `\\'hh` 이스케이프는 `\\ansicpg` 코드 페이지(한국어 949)로 읽는다."""
    text = rtf.decode("latin-1")
    m = re.search(r"\\ansicpg(\d+)", text[:2048])
    codec = codec_for_codepage(int(m.group(1)) if m else None)
    text, picts = _take_picts(_drop_groups(text, "{\\*\\fldinst"))
    text, table_cells = _mark_tables(text)
    out: str = rtf_to_text(text, encoding=codec, errors="replace")  # type: ignore[no-untyped-call]
    out = _render_tables(out, table_cells)
    # Word 목록 표시(`•<탭>`, `1.<탭>`)를 HTML 본문 변환 결과와 같은 Markdown 목록으로 맞춘다
    out = _BULLET_RE.sub("- ", out)
    out = _NUMBER_RE.sub(r"\1. ", out)
    return Body("rtf_pure", text=out, picts=picts, rtf=rtf.decode("latin-1"), charset=codec)


_RTF_CONTROL = re.compile(r"\\(?:'[0-9a-fA-F]{2}|[a-zA-Z]+-?\d* ?|.)")
_RTF_ROW = re.compile("\u2063ROW-(\\d+)\u2063(.*?)\u2063ENDROW\u2063", re.S)
_RTF_CELL = "\u2063CELL\u2063"


@dataclass(frozen=True)
class _RtfCell:
    right: int
    flags: frozenset[str]


def _mark_tables(rtf: str) -> tuple[str, list[list[_RtfCell]]]:
    """striprtf로 글자·문자셋을 읽되 표 경계와 칸 병합 속성은 잃지 않게 표시한다."""
    rows: list[list[_RtfCell]] = []
    flags: set[str] = set()
    in_row = False

    def control(m: re.Match[str]) -> str:
        nonlocal flags, in_row
        word = m.group().rstrip()
        if word == r"\trowd":
            rows.append([])
            flags = set()
            in_row = True
            return f"\u2063ROW-{len(rows) - 1}\u2063"
        if not in_row:
            return m.group()
        if word in (r"\clmgf", r"\clmrg", r"\clvmgf", r"\clvmrg"):
            flags.add(word[1:])
        elif word.startswith(r"\cellx"):
            rows[-1].append(_RtfCell(int(word[len(r"\cellx") :]), frozenset(flags)))
            flags = set()
        elif word == r"\cell":
            return _RTF_CELL
        elif word == r"\row":
            in_row = False
            return "\u2063ENDROW\u2063"
        return m.group()

    return _RTF_CONTROL.sub(control, rtf), rows


def _render_tables(text: str, definitions: list[list[_RtfCell]]) -> str:
    out: list[str] = []
    pending: list[tuple[list[str], list[_RtfCell]]] = []
    end = 0

    def flush() -> None:
        if pending:
            out.append("\n\n" + md_table(_rtf_grid(pending)) + "\n\n")
            pending.clear()

    for row in _RTF_ROW.finditer(text):
        between = text[end : row.start()]
        if between.strip():
            flush()
            out.append(between.rstrip())
        elif not pending:
            out.append(between.rstrip())
        cells = row.group(2).split(_RTF_CELL)
        if not cells[-1].strip():
            cells.pop()
        pending.append((cells, definitions[int(row.group(1))]))
        end = row.end()
    flush()
    out.append(text[end:].lstrip("\n") if end else text)
    return "".join(out)


def _rtf_grid(rows: list[tuple[list[str], list[_RtfCell]]]) -> list[list[str]]:
    # Word는 가로 병합을 clmgf/clmrg 대신 넓은 cellx 하나로 저장하기도 한다.
    # 표 전체의 칸 경계로 논리 격자를 만들어 두 표현을 같은 규칙으로 채운다.
    edges = sorted({0, *(cell.right for _, defs in rows for cell in defs)})
    positions = {edge: i for i, edge in enumerate(edges)}
    grid: list[list[str]] = []
    for values, defs in rows:
        row = [""] * (len(edges) - 1)
        left, horizontal = 0, ""
        for i, cell in enumerate(defs):
            value = values[i] if i < len(values) else ""
            if "clmrg" in cell.flags:
                value = horizontal
            for x in range(positions[left], positions[cell.right]):
                row[x] = grid[-1][x] if "clvmrg" in cell.flags and grid else value
            horizontal = row[positions[left]] if "clmgf" in cell.flags else horizontal
            if not ({"clmgf", "clmrg"} & cell.flags):
                horizontal = ""
            left = cell.right
        grid.append(row)
    return grid


_BULLET_RE = re.compile(r"^[ \t]*[•·▪◦●○■□][ \t]+", re.M)
_NUMBER_RE = re.compile(r"^[ \t]*(\d{1,3})[.)]\t+", re.M)


def _drop_groups(rtf: str, opener: str) -> str:
    """`opener`로 시작하는 그룹을 통째로 뺀다. 필드 명령(`{\\*\\fldinst HYPERLINK "..."}`)을 빼면 링크는
    보이는 글자만 남는다(HTML 본문의 링크 처리와 같다)."""
    out: list[str] = []
    i = 0
    while (j := rtf.find(opener, i)) >= 0:
        out.append(rtf[i:j])
        i = _group_end(rtf, j)
    out.append(rtf[i:])
    return "".join(out)


def _take_picts(rtf: str) -> tuple[str, list[bytes]]:
    """`{\\pict ...}` 그룹을 꺼내 PNG·JPEG 바이트로 돌려주고, 그 자리에 표시 문자열을 남긴다."""
    picts: list[bytes] = []
    out: list[str] = []
    i = 0
    while True:
        j = rtf.find("{\\pict", i)
        if j < 0:
            out.append(rtf[i:])
            break
        end = _group_end(rtf, j)
        group = rtf[j:end]
        data = _pict_bytes(group)
        out.append(rtf[i:j])
        if data:
            out.append(PICT_TOKEN.format(n=len(picts)))
            picts.append(data)
        i = end
    return "".join(out), picts


_GROUP_MARK = re.compile(r"\.|[{}]", re.S)


def _group_end(rtf: str, start: int) -> int:
    """`start`의 `{`와 짝인 `}` 다음 위치. 그림 16진 데이터가 길어 글자 하나씩 훑지 않고 괄호만 건너뛴다."""
    depth = 0
    for m in _GROUP_MARK.finditer(rtf, start):
        c = m.group()
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return m.end()
    return len(rtf)


def _pict_bytes(group: str) -> bytes | None:
    if "\\pngblip" not in group and "\\jpegblip" not in group:
        return None  # WMF·EMF 등은 이미지 텍스트화 대상이 아니다
    body = re.sub(r"\{\\\*[^{}]*\}", "", group)  # 설명 그룹(\*\blipuid 등) 제거
    body = re.sub(r"\\[a-zA-Z]+-?\d* ?", "", body)  # 제어어 제거
    hexdata = re.sub(r"[^0-9a-fA-F]", "", body)
    if len(hexdata) < 16:
        return None
    try:
        return bytes.fromhex(hexdata[: len(hexdata) // 2 * 2])
    except ValueError:
        return None
