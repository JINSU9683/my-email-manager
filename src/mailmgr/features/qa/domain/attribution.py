"""대화에서 본 글로 근거 번호가 없는 단위의 후보를 고른다."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, localcontext

from mailmgr.features.qa.domain.answer import INTERNAL_TEXT, Draft, neighbor_units
from mailmgr.features.qa.domain.ledger import Evidence, Ledger, valid_passage_line
from mailmgr.features.qa.domain.period import local_time

MAX_CANDIDATES = 3
MAX_NEW_EVIDENCE = 10
MAX_SEEN_MAILS = 50
MAX_MAIL_CHARS = 200_000

_REQUIRED = re.compile(
    r"(?:(?<![a-z0-9:])|(?<=\d{4}-\d{2}-\d{2}t))(?P<hour>\d{1,2}):(?P<minute>\d{2})(?::\d{2})?(?!\d)"
    r"|(?<![a-z0-9])(?:"
    r"(?P<year>\d{4})(?P<date_sep>[.-])(?P<ymonth>\d{1,2})(?P=date_sep)(?P<yday>\d{1,2})(?!\d)"
    r"|(?P<slash_month>\d{1,2})/(?P<slash_day>\d{1,2})(?!\d)"
    r"|(?:(?P<korean_year>\d{4})\s*년\s*)?(?P<month>\d{1,2})\s*월\s*(?P<day>\d{1,2})\s*일"
    r"|(?P<standalone_year>\d{4})\s*년"
    r"|(?P<code>(?<![a-z0-9]-)(?=[a-z0-9])"
    r"(?=(?:[a-z0-9]|-(?=[a-z0-9]))*[a-z])(?=(?:[a-z0-9]|-(?=[a-z0-9]))*[0-9])"
    r"[a-z0-9]+(?:-[a-z0-9]+)*)"
    r"|(?P<number>[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)(?P<scale>[만억])?"
    r"|(?P<word>[a-z]{3,})(?![a-z0-9])"
    r")"
)
_HANGUL = re.compile(r"[가-힣]{2,}")
_PARTICLES = ("에서", "으로", "은", "는", "이", "가", "을", "를", "의", "에", "로", "와", "과", "도")
_ABSENCE_SOURCE = re.compile(r"메일|원문|근거|자료|첨부")
_ABSENCE = re.compile(
    r"(?:찾지 못했|확인할 수 없|확인되지 않|명시되(?:어 있)?지 않|언급되지 않|나와 있지 않)"
    r"(?:았|었)?(?:습니다|다|음)?[.!?。！？…,'\"”’)\]」』*_\s]*$"
)


@dataclass(frozen=True)
class Tokens:
    required: frozenset[str]
    support: frozenset[str]


@dataclass(frozen=True)
class MailSource:
    mail_id: int
    text: str
    header: Mapping[str, object]
    owner_kind: str = "mail"
    part: str = "mail_body"
    attachment_id: int | None = None
    blob_hash: str | None = None


@dataclass(frozen=True)
class Attribution:
    cite: Mapping[int, tuple[int, ...]]
    drop: frozenset[int]
    absence: int
    ledger: int
    mail: int
    unmatched: int


def _number(value: str, scale: str | None) -> str:
    digits = value.replace(",", "")
    with localcontext() as context:
        context.prec = len(digits)
        number = Decimal(digits).scaleb({None: 0, "만": 4, "억": 8}[scale])
    normalized = format(number, "f")
    return normalized.rstrip("0").rstrip(".") if "." in normalized else normalized


def tokens(text: str) -> Tokens:
    # mail:·thread: 내부 표기와 뷰어 링크 경로는 사실이 아니다. 영문 단어로 읽으면 필수 토큰이 된다.
    text = INTERNAL_TEXT.sub(" ", unicodedata.normalize("NFC", text)).lower()
    required: set[str] = set()
    years: set[str] = set()
    for match in _REQUIRED.finditer(text):
        month = match["ymonth"] or match["slash_month"] or match["month"]
        year = match["year"] or match["korean_year"] or match["standalone_year"]
        if year:
            years.add(f"y:{int(year):04}")
        if month:
            day = match["yday"] or match["slash_day"] or match["day"]
            required.add(f"d:{int(month)}-{int(day)}")
        elif match["hour"]:
            required.add(f"t:{int(match['hour'])}:{match['minute']}")
        elif match["number"]:
            required.add(_number(match["number"], match["scale"]))
        elif not year:
            required.add(match["code"] or match["word"])
    support = {
        next(
            (
                word.removesuffix(particle)
                for particle in _PARTICLES
                if word.endswith(particle) and len(word) - len(particle) >= 2
            ),
            word,
        )
        for word in _HANGUL.findall(text)
    }
    return Tokens(frozenset(required), frozenset(support | years))


def is_absence(text: str) -> bool:
    text = " ".join(unicodedata.normalize("NFC", text).split())
    return bool(_ABSENCE_SOURCE.search(text) and _ABSENCE.search(text))


def evidence_text(evidence: Evidence) -> str:
    parts = [
        local_time(value) if key == "date" and isinstance(value, str) else value
        for key, value in evidence.header.items()
    ]
    parts.extend((evidence.table_header, evidence.text, evidence.label))
    if evidence.kind == "calculation":
        parts.extend(evidence.conditions.get(key) for key in ("expression", "result"))
    elif evidence.kind == "query":
        parts.append(evidence.count)
        for value in evidence.conditions.values():
            values = value if isinstance(value, (list, tuple)) else (value,)
            parts.extend(item for item in values if type(item) in (str, int, float))
    return " ".join(str(part) for part in parts if part is not None)


def _candidate_keys[Key](
    claim: Tokens,
    pool: Mapping[Key, Tokens],
    *,
    registered: Collection[Key] | None = None,
    new_left: int = MAX_CANDIDATES,
) -> list[Key]:
    """원천 순서를 유지하며 완전 일치나 필수를 모두 덮는 조합을 고른다."""

    def needs_registration(key: Key) -> bool:
        return registered is not None and key not in registered

    ranked = []
    for key, candidate in pool.items():
        if new_left <= 0 and needs_registration(key):
            continue
        if overlap := claim.required & candidate.required:
            ranked.append((key, overlap, len(claim.support & candidate.support)))
    full = sorted((row for row in ranked if row[1] == claim.required), key=lambda row: -row[2])
    selected: list[Key] = []
    for key, _, _ in full:
        if new_left <= 0 and needs_registration(key):
            continue
        selected.append(key)
        new_left -= needs_registration(key)
        if len(selected) == MAX_CANDIDATES:
            break
    if selected:
        return selected

    remaining = claim.required
    for _ in range(MAX_CANDIDATES):
        best = max(
            (row for row in ranked if new_left > 0 or not needs_registration(row[0])),
            key=lambda row: (len(remaining & row[1]), row[2]),
            default=None,
        )
        if best is None:
            break
        key, overlap, _ = best
        if remaining.isdisjoint(overlap):
            break
        selected.append(key)
        remaining -= overlap
        new_left -= needs_registration(key)
        if not remaining:
            return selected
    return []


def attribute(
    draft: Draft,
    ledger: Ledger,
    mail_sources: Callable[[], Sequence[MailSource]],
    *,
    max_new: int = MAX_NEW_EVIDENCE,
) -> Attribution:
    """장부 근거를 먼저 고르고, 필요한 경우에만 본 메일의 줄을 확인한다."""
    known = ledger.numbers
    existing: dict[int, Tokens] | None = None
    lines: dict[tuple[int, str], Tokens] | None = None
    sources: dict[tuple[int, str], MailSource] = {}
    registered: dict[tuple[int, str], int] = {}
    new_left = min(max_new, MAX_NEW_EVIDENCE)
    cite: dict[int, tuple[int, ...]] = {}
    drop: set[int] = set()
    ledger_count = mail_count = unmatched = 0
    for index, text in enumerate(draft.unsourced):
        if is_absence(text):
            drop.add(index)
            continue
        claim = tokens(text)
        if claim.required:
            if existing is None:
                existing = {number: tokens(evidence_text(ledger.get(number))) for number in sorted(known)}
            candidates = _candidate_keys(claim, existing)
        else:
            candidates = list(
                dict.fromkeys(
                    number
                    for unit in neighbor_units(draft, index)
                    for number in draft.units[unit].evidence
                    if number in known
                )
            )[:MAX_CANDIDATES]
        if candidates:
            cite[index] = tuple(candidates)
            ledger_count += 1
            continue
        if not claim.required or (new_left <= 0 and not registered):
            unmatched += 1
            continue
        if lines is None:
            lines = {}
            for source in mail_sources():
                for raw in source.text.split("\n"):
                    line = raw.strip()
                    key = (source.mail_id, line)
                    if key not in lines and valid_passage_line(line):
                        lines[key] = tokens(line)
                        sources[key] = source
        selected = _candidate_keys(claim, lines, registered=registered, new_left=new_left)
        for key in selected:
            number = registered.get(key)
            if number is None:
                source = sources[key]
                number = ledger.add_passage(
                    source.mail_id,
                    source.text,
                    key[1],
                    header=source.header,
                    owner_kind=source.owner_kind,
                    part=source.part,
                    attachment_id=source.attachment_id,
                    blob_hash=source.blob_hash,
                )
                if number is None:
                    break
                registered[key] = number
                new_left -= 1
            candidates.append(number)
        if selected and len(candidates) == len(selected):
            cite[index] = tuple(candidates)
            mail_count += 1
        else:
            unmatched += 1
    return Attribution(cite, frozenset(drop), len(drop), ledger_count, mail_count, unmatched)
