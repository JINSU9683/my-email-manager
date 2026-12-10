"""서명 경계의 머리 없는 인용(일반화 7c단계, 2026-12-06).

조각이 그 조각을 쓴 사람의 서명 블록으로 끝난 뒤 글이 더 있고, 그 글이 다른 사람의 서명 블록으로 끝나면
서명 뒤를 머리 없는 인용으로 나눈다. 머리 없이 앞 메일 본문을 붙여 회신한 메일에서 앞 메일의 글과 서명이
이 조각의 본문·서명으로 섞이던 것을 막는다(v1.3.2 QO-0043·0061·0075). 세 조건(쓴 사람 서명, 뒤 글, 다른
사람 서명)이 모두 있을 때만 나눈다. 나뉜 인용은 원본에도 머리가 없어 `header_absent`로 표시한다(2026-12-06
사용자 결정: 파싱 실패가 아니라 원본에 없음).

쓴 사람 서명 돌려보내기(2026-12-10 사용자 결정 "인용 머리를 따른다", `return_writer_signatures`):
안쪽 인용 머리 아래 글이 머리 보낸 사람이 아니라 바깥 조각을 쓴 사람의 서명으로 끝나고 바깥 조각에는 서명이
없으면, 쓴 사람이 다른 메일의 머리와 글을 자기 본문에 넣고 그 아래에 자기 서명을 단 것이다. 머리는 인용
경계로 그대로 따르고, 그 서명만 바깥 조각 끝으로 옮긴다(2026-12-09의 머리째 합치기를 대체: 서명이 글자인지
그림인지에 따라 경계가 갈렸다).
"""

from __future__ import annotations

from mailmgr.features.ingestion.domain.people import Person
from mailmgr.features.ingestion.domain.quotes import Segment
from mailmgr.features.ingestion.domain.signatures import (
    MAX_BLOCK_LINES,
    is_signature_block_line,
    signature_of,
)


def _marks(person: Person) -> tuple[str, ...]:
    """서명에서 그 사람을 알아볼 글자: 주소와 이름(대소문자 무시)."""
    return tuple(v.casefold() for v in (person.address, person.name) if v and len(v.strip()) >= 2)


def _names_any(text: str, marks: tuple[str, ...]) -> bool:
    folded = text.casefold()
    return any(m in folded for m in marks)


def _author(seg: Segment, mail_sender: Person | None) -> Person | None:
    if seg.kind == "new":
        return mail_sender
    header = seg.header
    if header is None or not (header.sender_name or header.sender_address):
        return None
    return Person(header.sender_name, header.sender_address)


def _cut(text: str, marks: tuple[str, ...], anchors: tuple[str, ...]) -> int | None:
    """쓴 사람 서명이 끝나고 다른 사람의 서명 있는 글이 시작하는 줄 번호. 없으면 None."""
    lines = text.split("\n")
    mentions = [i for i, line in enumerate(lines) if _names_any(line, marks)]
    if not mentions:
        return None
    seen: set[int] = set()
    for at in mentions:
        # 서명 블록은 MAX_BLOCK_LINES 줄을 넘지 않으므로 쓴 사람이 적힌 줄 아래 그만큼만 본다
        for cut in range(at + 1, min(len(lines), at + MAX_BLOCK_LINES + 1)):
            if cut in seen or lines[cut].strip() or not lines[cut - 1].strip():
                continue
            seen.add(cut)
            first = next((line for line in lines[cut:] if line.strip()), None)
            if first is None:
                break
            if is_signature_block_line(first) or not is_signature_block_line(lines[cut - 1]):
                continue  # 쓴 사람 서명이 아직 이어지거나(조직·주소·면책 문구 문단) 서명으로 끝나지 않는다
            # 서명 블록은 MAX_BLOCK_LINES 줄을 넘지 않으니 그 두 배만 보면 블록과 그 앞 본문이 들어온다
            # (긴 인용에서 자르는 자리마다 앞 전체를 다시 훑지 않게)
            head = "\n".join(lines[max(0, cut - 2 * MAX_BLOCK_LINES) : cut])
            tail = "\n".join(lines[cut:])
            mine = signature_of(head, anchors)
            if not mine or not _names_any(mine, marks):
                continue
            theirs = signature_of(tail, anchors)
            if theirs and not _names_any(theirs, marks):
                return cut
    return None


def split_signed_tails(
    segments: list[Segment], mail_sender: Person | None, anchors: tuple[str, ...] = ()
) -> list[Segment]:
    """조각마다 쓴 사람 서명 뒤의 다른 사람 서명 있는 글을 머리 없는 인용으로 떼어 바로 뒤에 둔다."""
    out: list[Segment] = []
    for seg in segments:
        author = _author(seg, mail_sender)
        marks = _marks(author) if author is not None else ()
        cut = _cut(seg.text, marks, anchors) if marks else None
        if cut is None:
            out.append(seg)
            continue
        lines = seg.text.split("\n")
        head = "\n".join(lines[:cut]).rstrip("\n")
        out.append(Segment(seg.kind, head, seg.header, seg.raw_html, seg.header_absent))
        out.append(
            Segment("quote", "\n".join(lines[cut:]).strip("\n"), None, seg.raw_html, header_absent=True)
        )
    return out


def _writer_signed(
    outer: Segment, inner: Segment, mail_sender: Person | None, anchors: tuple[str, ...]
) -> str:
    """inner 글 끝의 서명이 outer 쓴 사람의 것이면 그 서명(접미부), 아니면 빈 글. 근거가 분명할 때만."""
    if inner.kind != "quote" or inner.header is None:
        return ""
    author = _author(outer, mail_sender)
    mine = _marks(author) if author is not None else ()
    theirs = _marks(Person(inner.header.sender_name, inner.header.sender_address))
    if not mine or not theirs or set(mine) & set(theirs):
        return ""  # 쓴 사람이나 머리 보낸 사람을 모르거나 같은 사람이면 서명으로 가를 수 없다
    if signature_of(outer.text, anchors):
        return ""  # 바깥 쓴 사람의 서명이 이미 머리 위에 있다
    sig = signature_of(inner.text, anchors)
    return sig if sig and _names_any(sig, mine) and not _names_any(sig, theirs) else ""


def return_writer_signatures(
    segments: list[Segment], mail_sender: Person | None, anchors: tuple[str, ...] = ()
) -> list[Segment]:
    """안쪽 인용 글 끝의 바깥 쓴 사람 서명을 바로 앞 조각 끝으로 옮긴다. 인용 경계(머리)는 그대로다."""
    out: list[Segment] = []
    for seg in segments:
        sig = _writer_signed(out[-1], seg, mail_sender, anchors) if out and seg.header is not None else ""
        body = seg.text.replace("\r\n", "\n").rstrip()
        if not sig or not body.endswith(sig):
            out.append(seg)
            continue
        outer = out.pop()
        text = "\n\n".join(part.strip("\n") for part in (outer.text, sig) if part.strip())
        out.append(Segment(outer.kind, text, outer.header, outer.raw_html, outer.header_absent))
        out.append(Segment(seg.kind, body[: -len(sig)].rstrip(), seg.header, seg.raw_html, seg.header_absent))
    return out
