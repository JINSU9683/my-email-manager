"""새 본문 끝의 서명 판별. 본문은 보존하고 서명인 접미부만 돌려준다.

두 규칙을 차례로 쓴다. 둘 다 맺음말("감사합니다.", "Best regards,")은 본문에 남긴다.
1. 앵커 규칙(`strip_signature`): 줄 머리 `T/M/F +82` 전화나 사용자 설정 문구를 앵커로 찾고,
   그 위의 짧은 비문장 줄과 표 행을 거슬러 올라가며 흡수한다.
2. 서명 블록 규칙(`_signature_block`): 앵커가 없으면 끝에서 위로 서명 종류 줄(이름·연락처·조직·면책 문구·
   그림·표 행)을 모으고, 그 안의 가장 위 시작 줄(`--`, `이름 드림`, 이름 직함 줄)부터를 서명으로 본다.
"""

from __future__ import annotations

import re
from functools import lru_cache

# ── 앵커 규칙 ──────────────────────────────────────────────────────────────
_HS = r"[^\S\r\n]"  # 줄을 넘지 않는 공백
# mailto: 링크는 본문 중간의 수신인 멘션에도 나오므로 앵커로 쓰지 않는다.
SIGNATURE_ANCHOR_RE = re.compile(
    # 전화: 줄 머리의 T/M/F 접두어와 +82 국가번호(Markdown 강조 `**T**`도 허용)
    rf"^(?:{_HS}|[*_>])*[TMF](?:{_HS}|[*_.:])*\+{_HS}?82",
    re.M,
)
_ADDRESS_PREFIX = re.compile(r"(?:mailto:|@)[^\s<>]*$", re.I)
SIGNATURE_LINE_RE = re.compile(r"^[-_=─]{3,}\s*$")
SENTENCE_END_RE = re.compile(r"(?:다|요|음|함|니다|습니다)[.!?~]?\s*$")
MAX_SIGNATURE_LINE = 60
_MARKUP = re.compile(r"[*`\\]")  # Markdown 강조·코드·이스케이프 기호는 판정에서 뺀다


@lru_cache(maxsize=32)
def _anchor_pattern(anchors: tuple[str, ...]) -> re.Pattern[str]:
    phrases = [f"{_HS}+".join(map(re.escape, words)) for phrase in anchors if (words := phrase.split())]
    if not phrases:
        return SIGNATURE_ANCHOR_RE
    return re.compile(SIGNATURE_ANCHOR_RE.pattern + rf"|(?P<custom>(?i:{'|'.join(phrases)}))", re.M)


def _judged(line: str) -> str:
    return _MARKUP.sub("", line).strip()


def looks_like_signature_line(line: str) -> bool:
    """앵커 위로 거슬러 올라갈 때 이 줄을 서명으로 흡수할지 판정한다."""
    stripped = _judged(line)
    if not stripped:
        return True  # 서명 안의 빈 줄
    if stripped.startswith("|"):
        return _table_row_ok(line)  # 표 행은 칸 단위로 본다(그림 자리표시자 길이에 걸리지 않게)
    if SIGNATURE_LINE_RE.match(stripped):
        return True  # 구분선
    if len(stripped) > MAX_SIGNATURE_LINE:
        return False  # 긴 줄은 본문
    # 한국어 문장 종결어미로 끝나면 본문, 아니면 이름·직책·조직·연락처 같은 짧은 비문장 줄
    return not SENTENCE_END_RE.search(stripped)


def _is_sentence(line: str) -> bool:
    return bool(SENTENCE_END_RE.search(_judged(line)))


def _anchor_is_trailing(lines: list[str], idx: int) -> bool:
    """보완 규칙: 앵커 줄과 그 아래가 본문 문장이 아니어야 끝 서명의 앵커로 쓴다.

    앵커 줄부터 끝까지는 길이와 상관없이 지우므로(긴 주소·면책 문구), 그 안에 한국어 문장이
    있으면 본문 중간에 나온 연락처·홈페이지로 보고 이 앵커를 건너뛴다.
    """
    return not any(_is_sentence(line) for line in lines[idx:])


def _anchored_start(segment: str, anchors: tuple[str, ...]) -> int | None:
    """앵커 규칙으로 찾은 서명 시작 위치(줄 머리). 없거나 본문 전체가 지워지면 None."""
    lines = segment.split("\n")
    starts = [0]
    for line in lines[:-1]:
        starts.append(starts[-1] + len(line) + 1)
    seen: set[int] = set()
    for match in _anchor_pattern(anchors).finditer(segment):
        idx = segment.count("\n", 0, match.start())
        if idx in seen:
            continue
        if match.lastgroup == "custom" and _ADDRESS_PREFIX.search(segment[starts[idx] : match.start()]):
            continue
        seen.add(idx)
        if not _anchor_is_trailing(lines, idx):
            continue
        boundary = idx
        for j in range(idx - 1, -1, -1):
            if not looks_like_signature_line(lines[j]):
                break
            boundary = j
        if not segment[: starts[boundary]].strip():
            return None  # 본문이 남지 않으면 오탐으로 보고 원문을 지킨다
        return starts[boundary]
    return None


def strip_signature(segment: str, anchors: tuple[str, ...] = ()) -> str:
    """새 본문 끝의 회사 서명 블록을 지운 본문. 앵커가 없거나 본문이 다 지워지면 원문 그대로."""
    start = _anchored_start(segment, anchors)
    return segment if start is None else segment[:start].rstrip()


# ── 서명 블록 규칙(앵커가 없을 때) ───────────────────────────────────────────
_CLOSING = re.compile(
    r"(?:감사합니다|고맙습니다|best regards|kind regards|regards|thanks|thank you|sincerely|cheers)"
    r"[.!。,\s]*$",
    re.I,
)
_SIGNOFF = re.compile(r"^(?:[가-힣]{2,4}|[A-Z][a-z]+(?: [A-Z][a-z]+)*)\s*(?:드림|올림|배상)[.!]?$")
_TITLES = (
    "책임연구원|선임연구원|수석연구원|주임연구원|전임연구원|연구원|책임매니저|선임매니저|매니저|책임|선임|수석|주임"
    "|사원|대리|과장|차장|부장|팀장|파트장|그룹장|실장|센터장|본부장|소장|이사|상무|전무|부사장|사장|대표|프로"
)
_KO_NAME = re.compile(rf"^[가-힣]{{2,4}}\s+(?:{_TITLES})\S*(?:\s+\S+){{0,3}}$")
_EN_NAME = re.compile(r"^[A-Z][a-z]+(?:[ -][A-Z][a-z]+){1,3}(?:\s+[A-Za-z][\w&./-]*){0,4}$")
_SHORT_NAME = re.compile(r"^(?:[가-힣]{2,4}|[A-Z][a-z]+)$")
_CONTACT = re.compile(
    r"@|\d[\d ()+.-]{6,}\d|https?://|www\."
    r"|(?:팀|부서|센터|본부|연구원|연구소|사업부|주식회사|㈜|Co\.,? Ltd|GmbH|Inc\.?|Corp\.?|Engineering)"
    r"(?:\b|$|\s)",
    re.I,
)
# 면책 문구: 기밀·수신 대상 아님·잘못 받은 경우 발신자에게 알림·삭제 요청. "…바랍니다."처럼 문장으로 끝나도
# 서명 블록 끝 줄이다(2026-12-09: "수신 대상"·"발신자에게"·"잘못 전송" 꼴과 영어 "received … in error" 추가).
_NOTICE = re.compile(
    r"기밀|수신인|수신자|수신\s*대상|발신자에게|잘못\s*(?:전달|전송|발송|송신|수신)|무단|법적|보호되는 정보"
    r"|confidential|intended (?:solely|only)|privileged|disclaimer|unauthori[sz]ed"
    r"|received this (?:e-?mail|message|communication) in error",
    re.I,
)
_IMAGES_ONLY = re.compile(r"(?:\s*!\[[^\]]*\]\([^)]*\))+\s*")
_LIST = re.compile(r"^(?:[-*•] |\d+[.)] )")
_TABLE_RULE = re.compile(r":?-{2,}:?")
_CELL_SPLIT = re.compile(r"(?<!\\)\|")
MAX_INFO_LINE = 60
MAX_CONTACT_LINE = 120
MAX_BLOCK_LINES = 30


def _plain(line: str) -> str:
    return re.sub(r"[*_`]|\\(?=[|*_`\\])", "", line).strip()


def _cells(line: str) -> list[str] | None:
    """Markdown 표 행의 칸 글자들. 표 행이 아니면 None."""
    text = line.strip()
    if not text.startswith("|"):
        return None
    return [_plain(c) for c in _CELL_SPLIT.split(text.strip("|"))]


def _is_info(text: str) -> bool:
    """이름·직함·조직·주소·연락처 같은 짧은 비문장 글."""
    if not text or _IMAGES_ONLY.fullmatch(text):
        return True
    if _NOTICE.search(text):
        return True  # 면책 문구는 길이와 상관없이 서명이다
    if _LIST.match(text) or _CLOSING.search(text) or SENTENCE_END_RE.search(text):
        return False
    limit = MAX_CONTACT_LINE if _CONTACT.search(text) else MAX_INFO_LINE
    return len(_IMAGES_ONLY.sub("", text)) <= limit


def _table_row_ok(line: str) -> bool:
    cells = _cells(line) or []
    return all(_is_info(c) or _TABLE_RULE.fullmatch(c) for c in cells)


def _block_line(line: str) -> bool:
    text = _plain(line)
    if text.startswith("|"):
        return _table_row_ok(line)
    return text == "--" or _is_info(text)


def is_closing_line(line: str) -> bool:
    """맺음말("감사합니다", "Best regards,")이나 맺음 서명("이름 드림") 줄인가."""
    text = _plain(line)
    return bool(_CLOSING.search(text) or _SIGNOFF.match(text))


def is_images_only(line: str) -> bool:
    """그림 자리표시자만 있는 줄인가."""
    return bool(line.strip()) and bool(_IMAGES_ONLY.fullmatch(line))


def is_signature_block_line(line: str) -> bool:
    """서명 블록에 들 수 있는 줄(이름·연락처·조직·면책 문구·그림·표 행, `--`)인가."""
    return _block_line(line)


def _names(line: str) -> list[str]:
    cells = _cells(line)
    return [c for c in cells if c] if cells is not None else [_plain(line)]


def _starts(lines: list[str], i: int) -> bool:
    """i번 줄이 서명 시작 줄인가: `--`, `이름 드림`, (아래에 연락처·조직이 있는) 이름 직함 줄."""
    text = _plain(lines[i])
    rest = [s for s in lines[i + 1 :] if _plain(s)]
    if text == "--":
        return bool(rest)
    if text.startswith("|") and i > 0 and _plain(lines[i - 1]).startswith("|"):
        return False  # 표는 첫 행만 시작이 될 수 있다
    cells = _names(lines[i])
    if any(_SIGNOFF.match(c) for c in cells):
        return True
    evidence = any(_CONTACT.search(c) for s in rest for c in _names(s)) or (
        text.startswith("|") and any(_CONTACT.search(c) for c in cells[1:])
    )
    return evidence and any(_KO_NAME.match(c) or _EN_NAME.match(c) for c in cells)


def _signature_block(body_md: str) -> str:
    lines = body_md.rstrip().split("\n")
    top = len(lines)
    while top > 0 and len(lines) - top < MAX_BLOCK_LINES and _block_line(lines[top - 1]):
        top -= 1
    start = next((i for i in range(top, len(lines)) if _starts(lines, i)), None)
    if start is None and 0 < top < len(lines) and _CLOSING.search(_plain(lines[top - 1])):
        # 맺음말 바로 다음의 짧은 이름 한 줄("Best regards," 다음 "Alice")
        first = next((i for i in range(top, len(lines)) if _plain(lines[i])), None)
        if first is not None and _SHORT_NAME.match(_plain(lines[first])):
            start = first
    if start is None or not "\n".join(lines[:start]).strip():
        return ""  # 본문이 남지 않으면 서명으로 보지 않는다
    return "\n".join(lines[start:]).strip()


_ADDRESS = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")


def _is_roster(block: str) -> bool:
    """여러 사람의 주소를 줄마다 적은 연락처 명단인가(2026-12-09).

    서명은 보낸 사람 한 사람의 연락처다. 서로 다른 주소가 두 줄 이상에 나뉘어 있으면 행사 운영진·담당자
    안내처럼 본문이 소개하는 명단으로 보고 서명으로 떼지 않는다(`--` 구분자 뒤라도). 같은 주소를
    `mailto:`로 한 번 더 적은 한 사람 서명은 그대로 서명이다.
    """
    seen: set[str] = set()
    lines_with_new = 0
    for line in block.split("\n"):
        found = {a.casefold() for a in _ADDRESS.findall(line)} - seen
        if found:
            lines_with_new += 1
            seen |= found
    return len(seen) >= 2 and lines_with_new >= 2


def signature_of(body_md: str, anchors: tuple[str, ...] = ()) -> str:
    """새 본문 끝의 서명 접미부. 앵커 규칙이 먼저고, 앵커가 없으면 서명 블록 규칙을 쓴다.

    찾은 블록이 여러 사람 연락처 명단이면 서명이 아니다(`_is_roster`).
    """
    body_md = body_md.replace("\r\n", "\n")
    start = _anchored_start(body_md, anchors)
    sig = body_md[start:].strip() if start is not None else _signature_block(body_md)
    return "" if sig and _is_roster(sig) else sig
