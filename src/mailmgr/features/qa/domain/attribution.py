"""대화에서 본 글로 근거 번호가 없는 단위의 후보를 고른다."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, localcontext

from mailmgr.features.qa.domain.answer import Draft, neighbor_units
from mailmgr.features.qa.domain.ledger import Evidence, Ledger

MAX_CANDIDATES = 3
MAX_NEW_EVIDENCE = 10
MAX_SEEN_MAILS = 50
MAX_MAIL_CHARS = 200_000

_REQUIRED = re.compile(
    r"(?<![a-z0-9])(?:"
    r"(?P<year>\d{4})(?P<date_sep>[.-])(?P<ymonth>\d{1,2})(?P=date_sep)(?P<yday>\d{1,2})(?!\d)"
    r"|(?P<slash_month>\d{1,2})/(?P<slash_day>\d{1,2})(?!\d)"
    r"|(?P<month>\d{1,2})\s*월\s*(?P<day>\d{1,2})\s*일"
    r"|(?P<hour>\d{1,2}):(?P<minute>\d{2})(?!\d)"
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
    text = unicodedata.normalize("NFC", text).lower()
    required: set[str] = set()
    for match in _REQUIRED.finditer(text):
        month = match["ymonth"] or match["slash_month"] or match["month"]
        if month:
            day = match["yday"] or match["slash_day"] or match["day"]
            required.add(f"d:{int(month)}-{int(day)}")
            if match["year"]:
                required.add(f"y:{match['year']}")
        elif match["hour"]:
            required.add(f"t:{int(match['hour'])}:{match['minute']}")
        elif match["number"]:
            required.add(_number(match["number"], match["scale"]))
        else:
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
    return Tokens(frozenset(required), frozenset(support))


def is_absence(text: str) -> bool:
    text = " ".join(unicodedata.normalize("NFC", text).split())
    return bool(_ABSENCE_SOURCE.search(text) and _ABSENCE.search(text))


def evidence_text(evidence: Evidence) -> str:
    parts = [*evidence.header.values(), evidence.table_header, evidence.text, evidence.label]
    if evidence.kind == "calculation":
        parts.extend(evidence.conditions.get(key) for key in ("expression", "result"))
    return " ".join(str(part) for part in parts if part is not None)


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
    lines: list[tuple[MailSource, str, Tokens]] | None = None
    registered: dict[tuple[int, str], int | None] = {}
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
            candidates = sorted(
                (number for number, candidate in existing.items() if claim.required <= candidate.required),
                key=lambda number: -len(claim.support & existing[number].support),
            )[:MAX_CANDIDATES]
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
            lines = [
                (source, line.strip(), tokens(line))
                for source in mail_sources()
                for line in source.text.split("\n")
                if line.strip()
            ]
        ranked = sorted(
            (row for row in lines if claim.required <= row[2].required),
            key=lambda row: -len(claim.support & row[2].support),
        )
        for source, line, _ in ranked:
            key = (source.mail_id, line)
            if key not in registered and new_left > 0:
                registered[key] = ledger.add_passage(
                    source.mail_id,
                    source.text,
                    line,
                    header=source.header,
                    owner_kind=source.owner_kind,
                    part=source.part,
                    attachment_id=source.attachment_id,
                    blob_hash=source.blob_hash,
                )
                if registered[key] is not None:
                    new_left -= 1
            number = registered.get(key)
            if number is not None and number not in candidates:
                candidates.append(number)
                if len(candidates) == MAX_CANDIDATES:
                    break
        if candidates:
            cite[index] = tuple(candidates)
            mail_count += 1
        else:
            unmatched += 1
    return Attribution(cite, frozenset(drop), len(drop), ledger_count, mail_count, unmatched)
