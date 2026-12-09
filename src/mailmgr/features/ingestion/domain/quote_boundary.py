"""글자로 남은 인용 경계 판정과 중첩 조각 분리."""

from __future__ import annotations

import re

from mailmgr.features.ingestion.domain import quote_lines, quotes
from mailmgr.features.ingestion.domain.people import notes_name
from mailmgr.features.ingestion.domain.quotes import QuoteHeader, Segment
from mailmgr.features.ingestion.domain.when import parse_when

_SEPARATOR_RE = re.compile(
    r"^\s*-{3,}\s*(Original Message|Reply Message|원본 메시지|Forwarded message|전달된 메시지)\s*-{3,}\s*$",
    re.I,
)
# HTML을 Markdown으로 바꾸면 밑줄이 `\_`로 바뀐다.
_UNDERSCORE_SEPARATOR_RE = re.compile(r"^\s*+(?:\\?+_){32,}+\s*+$")

# Lotus Notes 전달: "----- Forwarded by 이름/조직 on 2026-08-03 09:12 -----"
_LOTUS_FORWARD_RE = re.compile(r"^\s*-{3,}\s*Forwarded by\s+(.+?)\s+on\s+(.+?)\s*-{3,}\s*$", re.I)


def split_text(text: str, *, bare_gt_quotes: bool = True) -> list[Segment]:
    """텍스트 본문을 새 본문과 인용 조각으로 나눈다. 머리 블록마다 한 조각, `>` 줄 묶음도 한 조각이다.

    인용 조각 안의 인용(한 줄 머리글 뒤 `>` 블록, 그 안의 구분선·머리 블록)도 같은 규칙으로 다시 나눈다.
    `bare_gt_quotes`가 거짓이면(HTML 본문) 한 줄 머리글도 머리 블록도 없는 `>` 줄 묶음은 본문으로 둔다.
    HTML에서는 그런 `>` 줄이 화살표·경로 표시나 들여쓰기용 blockquote일 수 있다.
    머리 없는 인용으로 분리하면 원본을 복원할 수 없고 본문에서 해당 줄만 빠진다.
    """
    return split_nested(_split_flat(text, bare_gt_quotes), bare_gt_quotes=bare_gt_quotes)


def _merge_empty_headers(segments: list[Segment]) -> list[Segment]:
    """본문이 빈 머리 있는 인용 + 바로 뒤 머리 없는 인용은 하나다(본문이 머리글보다 한 겹 깊은 `>`).

    따로 두면 복원 메일 본문이 비고 머리 없는 조각이 파싱 실패로 남는다(2026-11-26 파일럿 e2e).
    본문도 머리도 없는 인용 조각은 버린다. 회신 구분선만 남은 조각은 뒤에 인용이 이어지면 그 경계의 일부로
    버리고, 뒤에 인용이 없으면 경계가 아니므로 구분선 줄을 앞 조각 본문에 남긴다(2026-12-05 v1.3.1).
    앞 조각이 없으면(인용 안을 다시 나눈 단계) 그대로 두고 바깥 단계가 판단한다.
    """
    out: list[Segment] = []
    for k, seg in enumerate(segments):
        raw_header = seg.header.raw if seg.header else ""
        if seg.kind == "quote":
            if not raw_header and not seg.text.strip():
                continue
            if _SEPARATOR_RE.fullmatch(raw_header) and all(
                line.strip() in ("", "---") for line in seg.text.splitlines()
            ):
                if any(_is_real_quote(later) for later in segments[k + 1 :]):
                    continue
                if out:
                    last = out[-1]
                    text = "\n\n".join(t for t in (last.text.rstrip(), raw_header) if t)
                    out[-1] = Segment(last.kind, text, last.header, last.raw_html)
                    continue
        prev = out[-1] if out else None
        if (
            seg.kind == "quote"
            and not raw_header
            and prev is not None
            and prev.kind == "quote"
            and prev.header is not None
            and prev.header.raw
            and not prev.text.strip()
        ):
            out[-1] = Segment("quote", seg.text, prev.header, prev.raw_html or seg.raw_html)
            continue
        out.append(seg)
    return _drop_rules_before_quotes(out)


_RULE_RE = re.compile(r"^\s*+([-*_])(?:\s*+\1){2,}+\s*+$")


def _is_real_quote(seg: Segment) -> bool:
    return seg.kind == "quote" and bool((seg.header and seg.header.raw) or seg.text.strip())


def _drop_rules_before_quotes(segments: list[Segment]) -> list[Segment]:
    """인용 바로 앞 조각 끝의 수평선(`<hr>`의 `---` 등)은 경계의 일부다. 떼고 빈 새 본문 조각은 버린다."""
    out: list[Segment] = []
    for k, seg in enumerate(segments):
        if k + 1 < len(segments) and segments[k + 1].kind == "quote":
            lines = seg.text.rstrip().splitlines()
            if lines and _RULE_RE.match(lines[-1]):
                while lines and (not lines[-1].strip() or _RULE_RE.match(lines[-1])):
                    lines.pop()
                seg = Segment(seg.kind, "\n".join(lines), seg.header, seg.raw_html)
                if seg.kind == "new" and not seg.text.strip():
                    continue
        out.append(seg)
    return out


def split_nested(segments: list[Segment], *, bare_gt_quotes: bool = True) -> list[Segment]:
    """인용 조각마다 본문을 다시 나눠 인용의 인용을 따로 꺼낸다(HTML 인용 조각에도 쓴다).

    HTML 인용 조각 안에 글자로 남은 인용이 나뉘지 않아 복원 메일이 모자랐다(2026-11-26 파일럿 e2e).
    """
    out: list[Segment] = []
    for seg in segments:
        gt_marked = False  # 이 인용 자신이 `>` 겹으로 표시됐다
        while seg.kind == "quote" and (body := quote_lines.unquote(seg.text)) != seg.text:
            gt_marked = True
            # HTML blockquote 변환처럼 조각 전체가 `>`로 시작하면 그 겹은 이 인용 자신의 표시다.
            # 바깥 blockquote 안의 인용 표시 요소로 자른 조각은 겹이 여럿이다(머리 없는 `>` 묶음을
            # HTML에서 본문으로 두면서 남은 겹이 다시 잘리지 않게 됐다, 2026-12-02).
            seg = Segment("quote", body, seg.header, seg.raw_html)
        if seg.kind == "quote" and not (seg.header and seg.header.raw):
            lines = seg.text.splitlines()
            first = next((n for n, line in enumerate(lines) if line.strip()), None)
            if first is not None and quotes._wrote_match(lines[first]):
                # 머리 없는 인용이 한 줄 머리글로 시작하면 그 줄이 이 인용의 머리다
                rest = "\n".join(lines[first + 1 :]).strip("\n")
                seg = Segment("quote", rest, quotes.parse_wrote(lines[first].strip()), seg.raw_html)
        # 머리 블록으로 잘린 인용(Outlook식, 줄 앞 `>` 없음) 안의 머리 없는 `>` 줄 묶음은 인용된 사람이 쓴 글
        # (메뉴 경로 "> 사내 포털 > 정보보안" 등)이다. `>` 겹으로 표시된 인용 안의 더 깊은 `>` 겹만 인용으로
        # 본다(2026-12-09, 순수 텍스트 본문에서 그 줄이 인용으로 잘리고 뒤 글이 새 본문이 됐다).
        nested_bare = bare_gt_quotes and (gt_marked or not (seg.header and seg.header.raw))
        inner = _split_flat(seg.text, nested_bare) if seg.kind == "quote" else [seg]
        if seg.kind != "quote" or (len(inner) == 1 and inner[0].kind == "new"):
            out.append(seg)
            continue
        lead = inner[0].text if inner[0].kind == "new" else ""
        out.append(Segment("quote", lead, seg.header, seg.raw_html))
        out.extend(
            split_nested(inner[1:] if inner[0].kind == "new" else inner, bare_gt_quotes=bare_gt_quotes)
        )
    return _merge_empty_headers(out)


def attach_wrote_lines(segments: list[Segment]) -> list[Segment]:
    """머리 없는 인용 바로 앞 조각이 한 줄 머리글("…님이 작성:", "On … wrote:")로 끝나면
    그 줄을 인용의 머리로 옮긴다.

    HTML에서는 머리글 줄이 `blockquote` 밖(앞 문단)에 있어 서로 다른 조각으로 갈린다(2026-11-26 파일럿 e2e).
    """
    out: list[Segment] = []
    for seg in segments:
        if out and seg.kind == "quote" and not (seg.header and seg.header.raw):
            lines = out[-1].text.rstrip().splitlines()
            if lines and quotes._wrote_match(lines[-1]):
                prev = out[-1]
                out[-1] = Segment(prev.kind, "\n".join(lines[:-1]).rstrip(), prev.header, prev.raw_html)
                seg = Segment("quote", seg.text, quotes.parse_wrote(lines[-1].strip()), seg.raw_html)
        out.append(seg)
    return out


def _split_flat(text: str, bare_gt_quotes: bool = True) -> list[Segment]:
    lines = text.splitlines()
    segments: list[Segment] = []
    buf: list[str] = []
    kind = "new"
    header: QuoteHeader | None = None

    def flush() -> None:
        body = "\n".join(buf).strip("\n")
        if body.strip() or kind == "quote":
            segments.append(Segment(kind, body, header))
        buf.clear()

    i = 0
    while i < len(lines):
        line = lines[i]
        lotus = _LOTUS_FORWARD_RE.match(line)
        one_line = None if lotus else quotes._wrote_match(line)
        strict = quotes.parse_wrote(line.strip()) if one_line else None
        if lotus or (strict and (strict.sender_name or strict.sender_address) and strict.sent_local):
            # 날짜와 보낸 사람을 읽은 한 줄 머리글은 뒤에 '>' 줄이 없어도 인용의 시작이다
            # (HTML이 글자로 풀린 회신 사슬, 2026-11-26 파일럿 e2e). '>' 줄은 인용을 다시 나눌 때 벗긴다.
            flush()
            kind = "quote"
            if lotus:
                header = quotes._with_sent(
                    QuoteHeader(raw=line.strip(), sender_name=notes_name(lotus.group(1))),
                    parse_when(lotus.group(2)),
                )
            else:
                header = strict
            i += 1
            continue
        separator = _SEPARATOR_RE.match(line)
        if separator or _UNDERSCORE_SEPARATOR_RE.match(line):
            # 구분선과 머리 사이, 머리 항목 사이의 빈 줄은 건너뛴다. 구분선이 따로 문단인 HTML은
            # 글자로 풀면 빈 줄이 생겨 머리를 따로 읽었고, 보낸 사람으로 시작하지 않는 머리는
            # 보낸 시각을 잃었다(2026-12-02).
            block = quotes.read_header(lines, i + 1, context="quote")
            if block is not None:
                flush()
                kind = "quote"
                header = quotes.parse_header("\n".join(block.lines))
                i = block.end
                continue
            if separator:
                flush()
                kind = "quote"
                header = QuoteHeader(raw=line.strip())
                i += 1
                continue
        block = quotes.read_header(lines, i)
        if block is not None:
            _drop_forward_intro(buf)
            flush()
            kind = "quote"
            header = quotes.parse_header("\n".join(block.lines))
            i = block.end
            continue
        if kind == "new" and line.lstrip().startswith(">"):
            if not bare_gt_quotes and (bare_end := _bare_gt_block(lines, i, buf)) is not None:
                buf.extend(lines[i:bare_end])  # 머리 없는 `>` 줄 묶음은 화면에 보이는 본문 글이다(HTML)
                i = bare_end
                continue
            # 머리 블록 없는 '>' 인용: 바로 앞의 "... wrote:" 줄을 머리로 쓴다
            while buf and not buf[-1].strip():
                buf.pop()
            wrote = buf.pop() if buf and quotes._wrote_match(buf[-1]) else None
            flush()
            quoted: list[str] = []
            while i < len(lines) and (lines[i].lstrip().startswith(">") or not lines[i].strip()):
                quoted.append(re.sub(r"^\s*>\s?", "", lines[i]))
                i += 1
            leading = None if wrote else quotes._leading_header(quoted)
            if leading is not None:
                quote_header, quoted = leading
            else:
                quote_header = quotes.parse_wrote(wrote) if wrote else QuoteHeader(raw="")
            segments.append(Segment("quote", "\n".join(quoted).strip("\n"), quote_header))
            continue
        buf.append(line)
        i += 1
    flush()
    if not segments:
        segments.append(Segment("new", ""))
    return segments


def _drop_forward_intro(buf: list[str]) -> None:
    """머리 블록 바로 앞(빈 줄 건너뜀)의 전달 안내 줄은 구분선처럼 경계의 일부라 앞 본문에서 뗀다.

    일반화 8c단계(2026-12-06).
    """
    end = len(buf)
    while end and not buf[end - 1].strip():
        end -= 1
    if end and quotes._FORWARD_LINE_RE.match(quote_lines.plain_line(buf[end - 1])):
        del buf[end - 1 :]


def _bare_gt_block(lines: list[str], i: int, buf: list[str]) -> int | None:
    """i번째 줄부터의 `>` 줄 묶음이 머리 없는 묶음이면 그 끝(다음 줄 번호), 아니면 None.

    바로 앞(빈 줄 건너뜀) 줄이 한 줄 머리글이거나 묶음 맨 앞에 머리 블록이 있으면 머리 있는 인용이다.
    """
    previous = next((line for line in reversed(buf) if line.strip()), None)
    if previous is not None and quotes._wrote_match(previous):
        return None
    end = i
    quoted: list[str] = []
    while end < len(lines) and (lines[end].lstrip().startswith(">") or not lines[end].strip()):
        quoted.append(re.sub(r"^\s*>\s?", "", lines[end]))
        end += 1
    return None if quotes._leading_header(quoted) is not None else end
