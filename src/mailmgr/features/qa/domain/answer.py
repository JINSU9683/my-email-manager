"""Markdown의 출처 표시로 사실 단위를 나누고, 검증된 단위와 출처를 조립한다."""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import TypedDict

from mailmgr.features.qa.domain.ledger import Evidence, Ledger

_MARKER = re.compile(r"(?<!!)\[(\d+(?:\s*,\s*\d+)*)\](?!\()")
_MARKERS = re.compile(r"(?:(?<!!)\[\d+(?:\s*,\s*\d+)*\](?!\()\s*)+")
_LIST = re.compile(r"^(\s*)([-+*]|\d+[.)])\s+")
_HEADING = re.compile(r"^\s{0,3}#{1,6}\s+")
_BOLD_HEADING = re.compile(r"\*\*(?=\S)([^*\r\n]{1,40})(?<=\S)\*\*:?")
_TOOL_TAG = re.compile(r"<parameter|</parameter>|<\|?tool_call|</tool_call>")
_TOOL_IDENTIFIER = re.compile(r"^[a-z]+(?:_[a-z]+)+")
_NEXT_LIST_ITEM = re.compile(r"[^\S\r\n]*(?:\r\n|\r|\n)[ \t]*(?:[-+*]|\d+[.)])[ \t]+")
_IMAGE = re.compile(r"!\[([^\]]*)\]\(img:(\d+)\)")
_INTERNAL_ID = r"(?:thread|mail):[0-9]+(?![A-Za-z0-9_])"
# 출처 사후 짝짓기가 토큰에서 빼는 내부 표기와 조립이 만든 뷰어 링크 경로.
INTERNAL_TEXT = re.compile(rf"{_INTERNAL_ID}|\]\(/mail/[0-9]+\)")
_MAIL_ID = re.compile(r"mail:([0-9]+)")
_INTERNAL_TOKEN = rf"(?:`{_INTERNAL_ID}`|{_INTERNAL_ID})"
_INTERNAL_IDS = rf"{_INTERNAL_TOKEN}(?:[ \t]*(?:[,·/][ \t]*)?{_INTERNAL_TOKEN})*"
_INTERNAL_REFS = re.compile(
    # 연속한 앞 공백은 첫 자리에서만 훑는다.
    r"(?P<before>(?:(?<![ \t])[ \t]+)?)"
    rf"(?:\([ \t]*{_INTERNAL_IDS}[ \t]*\)|(?<![A-Za-z0-9_./:@-]){_INTERNAL_IDS})"
    r"(?P<after>[ \t]*)"
)
_SEPARATOR = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)*\|?\s*$")
# 출처 표시 바로 뒤의 문장부호·닫는 괄호는 단위가 아니라 앞 단위의 꼬리다.
_SENTENCE_END = re.compile(r"[.!?。！？](?=\s|$)")
_TAIL = re.compile(r"[.,;:!?。、，；：！？…)\]}\"'”’」』》〉]+")
_TRAILING = re.compile(_MARKERS.pattern + "(" + _TAIL.pattern + r")\s*(?:" + _MARKERS.pattern + r")?$")


@dataclass(frozen=True)
class Unit:
    """검증할 사실 글과 출처. code도 같은 단위이므로 검증 시 text와 함께 전달한다."""

    text: str
    evidence: tuple[int, ...]
    prefix: str = ""
    suffix: str = ""
    code: str = ""


@dataclass(frozen=True)
class _Piece:
    text: str = ""
    unit: int | None = None
    dependents: tuple[int, ...] = ()
    paragraph: int | None = None  # 같은 문단의 단위는 join으로 이어 붙인다.
    join: str = "\n"


@dataclass(frozen=True)
class Draft:
    units: tuple[Unit, ...]
    unsourced: tuple[str, ...]
    _pieces: tuple[_Piece, ...] = ()
    _order: tuple[int | str, ...] = ()
    spans: tuple[tuple[int, int], ...] = ()
    dropped_lines: int = 0
    _neighbors: tuple[tuple[int, ...], ...] = ()
    unit_spans: tuple[tuple[int, int], ...] = ()


@dataclass(frozen=True)
class Excerpt:
    seq: int
    text: str
    fallback: str
    owner_kind: str
    part: str
    attachment_id: int | None
    blob_hash: str | None


@dataclass(frozen=True)
class Citation:
    number: int
    kind: str
    mail_id: int | None = None
    header: dict[str, object] = field(default_factory=dict)
    excerpts: tuple[Excerpt, ...] = ()
    query: dict[str, object] = field(default_factory=dict)
    mail_ids: tuple[int, ...] = ()


class AnswerUnit(TypedDict):
    text: str
    verified: bool
    citations: list[int]


@dataclass(frozen=True)
class Answer:
    answer_md: str
    citations: tuple[Citation, ...]
    mail_ids: tuple[int, ...]
    outcome: str
    removed_count: int
    not_found: tuple[str, ...] = ()
    notices: tuple[str, ...] = ()
    answer_units: tuple[AnswerUnit, ...] = ()


def parse_draft(markdown: str, *, known: Iterable[int]) -> Draft:
    """known은 장부 번호 집합이다. units는 출처 있는 단위, unsourced는 나머지 글이다.

    목록·표 행은 한 단위이고, 문단만 출처 표시 묶음마다 나눈다. 제목·안내·부모 항목은
    뒤따르는 단위에 종속시켜 조립 때 빈 구조가 남지 않게 한다.
    """
    numbers = set(known)
    units: list[Unit] = []
    unsourced: list[str] = []
    order: list[int | str] = []
    pieces: list[_Piece] = []
    positions: list[int] = []
    bounds: list[tuple[int, int]] = []  # _order에 든 단위의 원문 범위
    scopes: list[int | tuple[str, int] | None] = []  # 문단 번호 또는 목록 기호와 들여쓰기
    spans: list[tuple[int, int]] = []
    structures: list[tuple[int, int, int]] = []  # piece, first line, exclusive last line
    lines = markdown.splitlines()
    ignored = {index for index, line in enumerate(lines) if line.strip() and _ignored_structure(line.strip())}
    short_headings = _short_headings(lines, ignored)
    offsets = [0]
    for raw in markdown.splitlines(keepends=True):
        offsets.append(offsets[-1] + len(raw))
    dropped_lines = 0
    i = 0
    previous: int | None = None

    def add(
        text: str,
        line: int,
        start: int,
        prefix: str = "",
        suffix: str = "",
        paragraph: int | None = None,
        join: str = "\n",
    ) -> None:
        nonlocal previous
        start += len(text) - len(text.lstrip())
        end = start + len(text.strip())
        evidence = tuple(
            dict.fromkeys(
                int(n) for marker in _MARKER.finditer(text) for n in marker[1].split(",") if int(n) in numbers
            )
        )
        tail = _TRAILING.search(text)
        if tail:
            text, suffix = text[: tail.start(1)], tail[1] + suffix
        clean = "\n".join(_MARKER.sub("", text).strip().splitlines())
        if not clean or _TAIL.fullmatch(re.sub(r"\s+", "", clean)):
            return
        bounds.append((start, end))
        item = _LIST.match(prefix)
        scopes.append((item[2][-1], len(item[1])) if item else paragraph)
        if evidence:
            previous = len(units)
            order.append(previous)
            units.append(Unit(clean, evidence, prefix, suffix))
            positions.append(line)
            pieces.append(_Piece(unit=previous, paragraph=paragraph, join=join))
        else:
            previous = None
            unsourced.append(clean)
            spans.append((start, end))
            order.append(clean + suffix)

    def structure(text: str, start: int, end: int) -> None:
        structures.append((len(pieces), start, end))
        pieces.append(_Piece(text=text))

    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        if not stripped:
            pieces.append(_Piece(text=""))
            i += 1
            continue
        fence = re.match(r"^\s*(`{3,}|~{3,})", line)
        if fence:
            end = i + 1
            while end < len(lines) and not re.match(
                r"^\s*" + re.escape(fence[1][0]) + r"{" + str(len(fence[1])) + r",}\s*$", lines[end]
            ):
                end += 1
            code = "\n".join(lines[i : min(end + 1, len(lines))])
            if previous is not None:
                units[previous] = replace(units[previous], code=units[previous].code + "\n" + code)
            i = end + 1
            continue
        if i in ignored:
            dropped_lines += 1
            i += 1
            continue
        if i in short_headings or _BOLD_HEADING.fullmatch(stripped):
            end = next(
                (j for j in range(i + 1, len(lines)) if j in short_headings or _is_heading(lines[j])),
                len(lines),
            )
            structure(line, i, end)
            dropped_lines += 1
            i += 1
            continue
        if _HEADING.match(line):
            level = len(stripped.split()[0])
            end = next(
                (
                    j
                    for j in range(i + 1, len(lines))
                    if _HEADING.match(lines[j]) and len(lines[j].strip().split()[0]) <= level
                ),
                len(lines),
            )
            structure(line, i, end)
            i += 1
            continue
        if _starts_table(lines, i):
            end = i + 2
            while end < len(lines) and "|" in lines[end] and lines[end].strip():
                end += 1
            structure(line + "\n" + lines[i + 1], i, end)
            for row in range(i + 2, end):
                if row in ignored:
                    dropped_lines += 1
                    continue
                content = lines[row].lstrip()
                start = offsets[row] + len(lines[row]) - len(content) + content.startswith("|")
                add(content.removeprefix("|").rstrip().removesuffix("|"), row, start, "| ", " |")
            i = end
            continue
        item = _LIST.match(line)
        next_item = _LIST.match(lines[i + 1]) if i + 1 < len(lines) else None
        parent = item is not None and next_item is not None and len(next_item[1]) > len(item[1])
        # 목록·표를 소개하는 짧은 안내 줄은 뒤따르는 단위에 종속시킨다.
        lead = (
            not item
            and len(stripped) <= 120
            and (
                stripped.endswith((":", "："))
                or (stripped.endswith((".", "。")) and ("다음" in stripped or "아래" in stripped))
            )
            and not _MARKER.search(line)
        )
        start = i + 1
        while lead and start < len(lines) and not lines[start].strip():
            start += 1
        follows = start < len(lines) and (bool(_LIST.match(lines[start])) or _starts_table(lines, start))
        if parent or (lead and follows):
            end = i + 1 if parent else start
            while end < len(lines) and lines[end].strip():
                child = _LIST.match(lines[end])
                if parent and child and item and len(child[1]) <= len(item[1]):
                    break
                if not child and "|" not in lines[end] and (parent or not lines[end][:1].isspace()):
                    break
                end += 1
            structure(line, i, end)
            i += 1
            continue
        if item:
            end = i + 1
            while (
                end < len(lines)
                and lines[end].strip()
                and not (
                    _LIST.match(lines[end])
                    or _is_heading(lines[end])
                    or end in short_headings
                    or end in ignored
                    or lines[end].lstrip().startswith(("```", "~~~"))
                )
            ):
                indent = len(lines[end]) - len(lines[end].lstrip())
                if indent <= len(item[1]):
                    break
                end += 1
            start = offsets[i] + item.end()
            add(markdown[start : offsets[end]], i, start, line[: item.end()])
            i = end
            continue
        if _IMAGE.fullmatch(stripped):
            structure(line, -1, len(lines))
            i += 1
            continue
        end = i + 1
        while (
            end < len(lines)
            and lines[end].strip()
            and not (
                _LIST.match(lines[end])
                or _is_heading(lines[end])
                or end in short_headings
                or end in ignored
                or lines[end].lstrip().startswith(("```", "~~~"))
            )
        ):
            if end + 1 < len(lines) and _SEPARATOR.match(lines[end + 1]):
                break
            end += 1
        paragraph = markdown[offsets[i] : offsets[end]]
        offset, join = 0, "\n"
        for marker in _MARKERS.finditer(paragraph):
            if marker.start() < offset:
                continue
            cut = marker.end()
            tail = _TAIL.match(paragraph, cut)
            close = marker.start() + len(marker[0].rstrip())
            if tail:
                cut = tail.end()
                after_tail = _MARKERS.match(
                    paragraph, cut + len(paragraph[cut:]) - len(paragraph[cut:].lstrip())
                )
                if after_tail:
                    cut = after_tail.end()
            elif close < len(paragraph) and paragraph[close].isalnum():
                # "[1][2]에 포함되어"처럼 글자가 바로 붙으면 문장 중간이다. 그 문장 끝에서 자른다
                # (표시에서 자르면 "문서는 [1][2]"만 남아 답이 끊겼다, 2026-11-26 파일럿 e2e).
                stop = _SENTENCE_END.search(paragraph, close)
                if stop is None:
                    continue
                cut = stop.end()
                after = _MARKERS.match(paragraph, cut + len(paragraph[cut:]) - len(paragraph[cut:].lstrip()))
                if after:
                    cut = after.end()
            add(paragraph[offset:cut], i, offsets[i] + offset, paragraph=i, join=join)
            gap = re.match(r"\s*", paragraph[cut:])
            join = "\n" if gap and "\n" in paragraph[marker.start() : cut + gap.end()] else " "
            offset = cut
        add(paragraph[offset:], i, offsets[i] + offset, paragraph=i, join=join)
        i = end
    for index, first, last in structures:
        pieces[index] = replace(
            pieces[index], dependents=tuple(n for n, pos in enumerate(positions) if first < pos < last)
        )

    def adjacent(first: int, second: int) -> bool:
        scope = scopes[first]
        if scope is None or scope != scopes[second]:
            return False
        if isinstance(scope, int):
            return True
        return _NEXT_LIST_ITEM.fullmatch(markdown, bounds[first][1], bounds[second][0]) is not None

    neighbors = []
    for index, unit in enumerate(order):
        if not isinstance(unit, str):
            continue
        neighbors.append(
            tuple(
                neighbor
                for other in (index - 1, index + 1)
                if 0 <= other < len(order)
                and isinstance(neighbor := order[other], int)
                and adjacent(min(index, other), max(index, other))
            )
        )
    return Draft(
        tuple(units),
        tuple(unsourced),
        tuple(pieces),
        tuple(order),
        tuple(spans),
        dropped_lines,
        tuple(neighbors),
        tuple(bound for unit, bound in zip(order, bounds, strict=True) if isinstance(unit, int)),
    )


def _ignored_structure(line: str) -> bool:
    return (
        _tool_remnant(line)
        or line.lower().startswith("not_found")
        or not any(char.isalnum() for char in line)
    )


def _tool_remnant(line: str) -> bool:
    return bool(_TOOL_TAG.search(line) or _TOOL_IDENTIFIER.match(line.lstrip(" \t*_`")))


def _starts_table(lines: Sequence[str], index: int) -> bool:
    return index + 1 < len(lines) and "|" in lines[index] and bool(_SEPARATOR.match(lines[index + 1]))


def _short_headings(lines: Sequence[str], ignored: Collection[int]) -> set[int]:
    headings = set()
    following = len(lines)
    for index in range(len(lines) - 1, -1, -1):
        line = lines[index].strip()
        if not line:
            continue
        if (
            index not in ignored
            and following < len(lines)
            and (_LIST.match(lines[following]) or _starts_table(lines, following))
            and not (_LIST.match(line) or _is_heading(line) or _starts_table(lines, index))
        ):
            unstyled = line.strip("*_`~").strip()
            plain = "".join(char for char in unstyled if char.isalnum() or char.isspace()).strip()
            if (
                0 < len(plain) <= 20
                and not any(char.isnumeric() for char in plain)
                and not unstyled.endswith(("다", "요", ".", "!", "?", ":", "。", "！", "？", "："))
                and not plain.endswith(("다", "요"))
            ):
                headings.add(index)
        following = index
    return headings


def _is_heading(line: str) -> bool:
    return bool(_HEADING.match(line) or _BOLD_HEADING.fullmatch(line.strip()))


def annotate(
    markdown: str,
    draft: Draft,
    cite: Mapping[int, Sequence[int]],
    drop: Collection[int],
    *,
    inserted: list[int] | None = None,
) -> str:
    """근거를 붙이거나 단위를 지운다. inserted에는 붙인 번호 묶음의 최종 위치를 남긴다."""
    for index in sorted(cite.keys() | set(drop), reverse=True):
        start, end = draft.spans[index]
        if index in drop:
            first = markdown.rfind("\n", 0, start) + 1
            last = markdown.find("\n", end)
            last = len(markdown) if last == -1 else last + 1
            remainder = markdown[first:start] + markdown[end:last]
            item = _LIST.match(remainder)
            if not (remainder[item.end() :] if item else remainder).strip(" |\t\r\n"):
                start, end = first, last
            replacement = ""
        else:
            start = end
            replacement = " " + "".join(f"[{number}]" for number in cite[index])
        if inserted is not None:
            # 뒤에서부터 고치므로 이미 붙인 번호는 이번 편집 뒤에 있다.
            shift = len(replacement) - (end - start)
            inserted[:] = [offset + shift for offset in inserted]
            if replacement:
                inserted.append(start + 1)
        markdown = markdown[:start] + replacement + markdown[end:]
    return markdown


def neighbor_units(draft: Draft, index: int) -> tuple[int, ...]:
    """같은 문단이나 목록의 바로 앞뒤 사실 단위 첨자를 돌려준다."""
    return draft._neighbors[index] if draft._neighbors else ()


def _render_unit(unit: Unit, markers: str) -> str:
    return unit.prefix + unit.text + " " + markers + unit.suffix + unit.code


def _render(draft: Draft, rendered: dict[int, str]) -> str:
    output: list[str] = []
    last: int | None = None
    for piece in draft._pieces:
        if piece.unit is not None:
            if piece.unit in rendered:
                line = rendered[piece.unit]
                if output and piece.paragraph is not None and piece.paragraph == last:
                    output[-1] += piece.join + line
                else:
                    output.append(line)
                last = piece.paragraph
        else:
            if not piece.text or not rendered.keys().isdisjoint(piece.dependents):
                output.append(piece.text)
            last = None
    return "\n".join(output)


def kept_markdown(draft: Draft, keep: Iterable[int]) -> str:
    """메인에 돌려줄 답에는 장부의 근거 번호를 그대로 붙인다."""
    rendered: dict[int, str] = {}
    for i in keep:
        unit = draft.units[i]
        rendered[i] = _render_unit(unit, "".join(f"[{n}]" for n in unit.evidence))
    return _render(draft, rendered).strip()


def answer_units(
    draft: Draft,
    keep: set[int],
    citation_numbers: Mapping[int, int] | None = None,
    known_mails: Collection[int] | None = None,
) -> tuple[AnswerUnit, ...]:
    """known_mails를 주면 조립처럼 단위 글의 내부 표기를 뷰어 링크로 바꾸거나 지운다."""
    units: list[AnswerUnit] = []
    for index in draft._order or tuple(range(len(draft.units))) + draft.unsourced:
        if isinstance(index, str):
            text = index if known_mails is None else _without_internal_refs(index, known_mails)
            units.append(AnswerUnit(text=text, verified=False, citations=[]))
            continue
        unit = draft.units[index]
        verified = index in keep
        numbers = unit.evidence if verified else ()
        citations = (
            list(dict.fromkeys(citation_numbers[n] for n in numbers))
            if citation_numbers is not None
            else list(numbers)
        )
        text = unit.text + unit.suffix + unit.code
        text = _IMAGE.sub(lambda match: match[1], text)
        if known_mails is not None:
            text = _without_internal_refs(text, known_mails)
        units.append(AnswerUnit(text=text, verified=verified, citations=citations))
    return tuple(units)


def compose(
    draft: Draft,
    ledger: Ledger,
    *,
    keep: Iterable[int] | None = None,
    not_found: Iterable[str] = (),
    notices: Iterable[str] = (),
) -> Answer:
    """keep은 검증을 통과한 units의 0부터 시작하는 첨자다. 생략하면 모든 단위를 쓴다.

    mail_ids에는 삭제 반영을 위해 빠진 단위와 조회 목록의 메일까지 포함한다.
    """
    selected = set(range(len(draft.units)) if keep is None else keep)
    selected.intersection_update(range(len(draft.units)))
    citations: list[Citation] = []
    keys: dict[tuple[str, int], int] = {}
    links: dict[int, tuple[int, str]] = {}
    all_mails: dict[int, None] = {}

    def collect(number: int) -> None:
        evidence = ledger.get(number)
        if evidence.mail_id is not None:
            all_mails[evidence.mail_id] = None
        all_mails.update(dict.fromkeys(evidence.mail_ids))
        for source in evidence.sources:
            collect(source)

    for unit in draft.units:
        for number in unit.evidence:
            collect(number)

    def cite(e: Evidence) -> tuple[int, str]:
        if e.number in links:
            return links[e.number]
        if e.kind == "calculation":
            # 입력 근거를 먼저 출처로 올리고 그 출처 번호를 계산 출처에 적는다.
            sources = list(dict.fromkeys(cite(ledger.get(n))[0] for n in e.sources))
            citations.append(
                Citation(
                    len(citations) + 1,
                    "query",
                    query={
                        "tool": "calculate",
                        "label": e.label,
                        "expression": e.conditions.get("expression"),
                        "result": e.conditions.get("result"),
                        "sources": sources,
                    },
                )
            )
            links[e.number] = (len(citations), f"#cite-{len(citations)}")
            return links[e.number]
        key = ("query", e.number) if e.kind == "query" else ("mail", int(e.mail_id or 0))
        if key not in keys:
            keys[key] = len(citations)
            query: dict[str, object] = {}
            if e.kind == "query":
                query = {
                    "tool": e.tool,
                    "conditions": e.conditions,
                    "label": e.label,
                    "count": e.count,
                    "mailbox_filter": e.mailbox_filter,
                    **({"result": e.text} if e.text else {}),
                }
            citations.append(
                Citation(len(citations) + 1, key[0], e.mail_id, e.header, query=query, mail_ids=e.mail_ids)
            )
        index = keys[key]
        citation = citations[index]
        anchor = f"#cite-{citation.number}"
        if e.kind in {"passage", "chunk"}:
            seq = len(citation.excerpts)
            text = e.text[:300] + "…" if e.kind == "chunk" else e.text
            excerpt = Excerpt(seq, text, e.fallback, e.owner_kind, e.part, e.attachment_id, e.blob_hash)
            citations[index] = replace(citation, excerpts=(*citation.excerpts, excerpt))
            anchor += f"-{seq}"
        links[e.number] = (citation.number, anchor)
        return links[e.number]

    rendered: dict[int, str] = {}
    for index, unit in enumerate(draft.units):
        if index not in selected:
            continue
        markers: dict[int, str] = {}
        for n in unit.evidence:
            number, anchor = cite(ledger.get(n))
            markers.setdefault(number, f"[{number}]({anchor})")
        rendered[index] = _render_unit(unit, "".join(markers.values()))
    cited_mails = {c.mail_id for c in citations if c.kind == "mail"}

    def image_link(match: re.Match[str]) -> str:
        try:
            image = ledger.image(int(match[2]))
        except KeyError:
            return ""
        if image.mail_id not in cited_mails:
            return ""
        return f"![{match[1]}](/api/mails/{image.mail_id}/images/{image.blob_hash})"

    markdown = _IMAGE.sub(image_link, _render(draft, rendered)).strip()
    # 모델이 옮겨 쓴 내부 표기(2026-12-05): 장부에 있는 메일은 뷰어 링크로, 나머지는 지운다.
    known_mails = ledger.mail_ids
    all_mails.update(dict.fromkeys(sorted(linked_mails(markdown, known_mails))))
    markdown = _without_internal_refs(markdown, known_mails)
    missing = tuple(not_found)
    removed = len(draft.unsourced) + len(draft.units) - len(selected)
    outcome = "unknown" if not selected else "partial" if removed or missing else "answered"
    return Answer(
        markdown,
        tuple(citations),
        tuple(all_mails),
        outcome,
        removed,
        missing,
        tuple(notices),
        answer_units(draft, selected, {n: number for n, (number, _) in links.items()}, known_mails),
    )


def _without_internal_refs(text: str, known_mails: Collection[int] = ()) -> str:
    """내부 표기를 지운다. known_mails에 있는 `mail:번호`는 메일 뷰어 링크로 바꾼다."""

    def space(match: re.Match[str]) -> str:
        links = [
            f"[메일 열기](/mail/{mid})"
            for mid in dict.fromkeys(int(n) for n in _MAIL_ID.findall(match[0]))
            if mid in known_mails
        ]
        if links:
            joined = ", ".join(links)
            if match[0].strip().startswith("("):
                joined = f"({joined})"
            return match["before"] + joined + match["after"]
        # 남은 말이 조사나 문장부호로 시작하면 앞말과 바로 잇는다.
        if not match["after"] or _TAIL.match(text, match.end()):
            return ""
        if match.start() == 0 or text[match.start() - 1] == "\n":
            return match["before"]
        return match["after"]

    return _INTERNAL_REFS.sub(space, text)


def linked_mails(text: str, known_mails: Collection[int]) -> set[int]:
    """_without_internal_refs가 뷰어 링크로 바꿀 메일 번호."""
    found = {int(n) for match in _INTERNAL_REFS.finditer(text) for n in _MAIL_ID.findall(match[0])}
    return found.intersection(known_mails)


def compose_unsourced(
    markdown: str,
    *,
    not_found: Iterable[str] = (),
    notices: Iterable[str] = (),
    strip_citations: bool = False,
) -> Answer:
    """근거 없는 답. 이미지 표시를 지우고, 답장 모드에서는 근거 번호와 내부 참조도 제거한다.

    출처·메일·답 단위가 없으므로 화면은 답 전체를 확정 답으로 보인다.
    """
    text = _IMAGE.sub("", markdown)
    if strip_citations:
        # 근거 표시가 있던 줄의 줄바꿈은 유지한다.
        text = _MARKERS.sub(lambda match: match[0][len(match[0].rstrip()) :], text)
        text = _without_internal_refs(text)
    missing = tuple(not_found)
    return Answer(text.strip(), (), (), "partial" if missing else "answered", 0, missing, tuple(notices))
