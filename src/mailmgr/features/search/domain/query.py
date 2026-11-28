"""검색 정책과 평가 계산. 입출력과 모델 의존성이 없다."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import date, timedelta
from typing import cast

from mailmgr.core.evidence import EvidenceAliases, matched_ids


@dataclass(frozen=True)
class SearchTuning:
    # 제목, 본문, 첨부, 제목·본문 조각, 첨부 조각
    bm25: tuple[float, float, float, float, float] = (3.0, 1.0, 0.7, 0.5, 0.5)
    rrf_k: int = 30
    variant_weight: float = 0.35
    keyword_weight: float = 0.25
    vector_weight: float = 1.0
    candidates: int = 50
    vector_chunks: int = 200
    wider_chunks: int = 1000
    minimum_filtered: int = 10
    expansion_seeds: int = 10
    expansion_limit: int = 20
    rerank_limit: int = 10
    document_tokens: int = 500
    result_limit: int = 100
    page_size: int = 20
    preview_chars: int = 150
    rewrite_timeout: float = 8.0
    # 첨부 이름 목록의 가중치 계수(키워드·벡터 목록 가중치에 곱한다). 0이면 이름 목록을 쓰지 않는다.
    # 검색 품질 평가 세트에서 0·0.25·0.5·1.0을 비교해 정한다. 이 값 하나만 바꾼다.
    # 샘플 96문항(질의 변환·리랭커 없이)에서 0·0.25·0.5·1.0의 MRR이 0.840·0.729·0.681·0.591로
    # 이름 목록을 더할수록 떨어졌다(2026-11-15). 이름 색인은 find_attachment에만 쓴다.
    filename_factor: float = 0.0
    filename_candidates: int = 20
    exact_identifier_limit: int = 3
    exact_identifier_max_matches: int = 3


TUNING = SearchTuning()
MAX_QUERY_LENGTH = 2000
MAX_VARIANTS = 3
# 기간일 가능성을 넓게 인정한다. 애매한 표현은 모델 해석을 보존하고,
# 단서가 전혀 없는 질문에만 모델이 덧붙인 기간을 버린다.
_PERIOD_EXPRESSION = re.compile(
    r"\d|지난|이번|다음|최근|요즘|어제|그제|그저께|오늘|내일|올해|작년|재작년|내년"
    r"|금주|전주|월|주|분기|반기|연말|연초"
    r"|\b(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?"
    r"|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?"
    r"|mon(?:day)?|tue(?:s(?:day)?)?|wed(?:nesday)?|thu(?:r(?:s(?:day)?)?)?"
    r"|fri(?:day)?|sat(?:urday)?|sun(?:day)?|today|yesterday|tomorrow|weeks?|months?"
    r"|years?|quarters?|recent(?:ly)?|last|this|next|since|until|before|after|ago)\b",
    re.I,
)
# 주는 월요일~일요일. 모델마다 "이번 주", "둘째 주"를 다르게 잘라 코드가 계산한 기간을 문맥으로 준다.
# 지명(전주)·다른 뜻(차주)과 겹치는 말과 "주말"은 넣지 않는다.
_RELATIVE_WEEK = re.compile(r"(지난|이번|다음)\s*주(?!\s*말)|금주|\b(last|this|next)\s+week\b", re.I)
_WEEK_OFFSETS = {"지난": -1, "last": -1, "이번": 0, "this": 0, "금주": 0, "다음": 1, "next": 1}
_WEEK_LABELS = {-1: "지난주", 0: "이번 주", 1: "다음 주"}
_MONTH_WEEK = re.compile(
    r"(?:(\d{4})\s*년\s*)?(\d{1,2})\s*월\s*(첫|둘|셋|넷|다섯|마지막|[1-5])\s*(?:번)?\s*(?:째)?\s*주(?:\s*차)?(?!\s*말)"
)
_ORDINALS = {"첫": 1, "둘": 2, "셋": 3, "넷": 4, "다섯": 5}
# 계산한 주 하나 말고 다른 기간 단서가 남으면 모델 해석을 보존한다.
_OTHER_PERIOD = re.compile(
    r"이번|다음|지난|금주|비교|대비|이후|이전|부터|까지|\d|요일|주말"
    r"|\b(this|next|last|after|before|since|until|monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b",
    re.I,
)


def _text(value: object, maximum: int = MAX_QUERY_LENGTH) -> str:
    return value.strip() if isinstance(value, str) and len(value.strip()) <= maximum else ""


def valid_date(value: object) -> str | None:
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return None
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        return None


@dataclass(frozen=True)
class Filters:
    from_date: str | None = None
    to_date: str | None = None
    people: tuple[str, ...] = ()

    def payload(self) -> dict[str, object]:
        return {"from": self.from_date, "to": self.to_date, "people": list(self.people)}


def parse_filters(data: Mapping[str, object]) -> Filters:
    start, end = valid_date(data.get("from")), valid_date(data.get("to"))
    if start and end and start > end:
        start = end = None
    people = data.get("people", [])
    names = (
        tuple(dict.fromkeys(t for p in people if (t := _text(p, 200))))
        if isinstance(people, (list, tuple))
        else ()
    )
    return Filters(start, end, names[:20])


@dataclass(frozen=True)
class Rewrite:
    query: str
    variants: tuple[str, ...] = ()
    filters: Filters = Filters()

    def payload(self) -> dict[str, object]:
        return {"query": self.query, "variants": list(self.variants), "filters": self.filters.payload()}


def parse_rewrite(
    response: str | Mapping[str, object], original: str, *, today: date | None = None
) -> Rewrite:
    try:
        raw = (
            json.loads(response.removeprefix("```json").removesuffix("```").strip())
            if isinstance(response, str)
            else response
        )
    except (ValueError, TypeError):
        return Rewrite(original)
    if not isinstance(raw, Mapping):
        return Rewrite(original)
    query = _text(raw.get("query")) or original
    variants = raw.get("variants", [])
    cleaned = (
        tuple(dict.fromkeys(t for v in variants if (t := _text(v)) and t != query))
        if isinstance(variants, (tuple, list))
        else ()
    )
    filters = raw.get("filters", raw)
    parsed_filters = parse_filters(filters) if isinstance(filters, Mapping) else Filters()
    if not _PERIOD_EXPRESSION.search(original):
        parsed_filters = Filters(people=parsed_filters.people)
    # 질문이 달력 주 하나만 말하는데 모델이 다른 날짜를 돌려주면 계산한 주로 바로잡는다.
    # 여러 기간을 비교하거나 범위를 확장·좁히는 질문은 모델 해석을 보존한다.
    if today is not None and isinstance(raw.get("filters"), Mapping):
        weeks = {(start, end) for _, start, end in _weeks(today, original)}
        rest = _MONTH_WEEK.sub(" ", _RELATIVE_WEEK.sub(" ", original))
        if len(weeks) == 1 and not _OTHER_PERIOD.search(rest):
            start, end = weeks.pop()
            parsed_filters = Filters(start, end, parsed_filters.people)
    return Rewrite(query, cleaned[:MAX_VARIANTS], parsed_filters)


def _monday(day: date) -> date:
    return day - timedelta(days=day.weekday())


def _week(monday: date) -> tuple[str, str]:
    return monday.isoformat(), (monday + timedelta(days=6)).isoformat()


def _month_week(year: int, month: int, nth: int | None) -> date | None:
    """달의 N째 주 월요일. 그 달 첫 목요일이 든 주가 첫째 주, 마지막 목요일이 든 주가 마지막 주다."""
    if not 1 <= month <= 12:
        return None
    first = date(year, month, 1)
    if nth is None:
        last = date(year + month // 12, month % 12 + 1, 1) - timedelta(days=1)
        return _monday(last - timedelta(days=(last.weekday() - 3) % 7))
    monday = _monday(first + timedelta(days=(3 - first.weekday()) % 7)) + timedelta(weeks=nth - 1)
    return monday if (monday + timedelta(days=3)).month == month else None


def _weeks(today: date, original: str) -> list[tuple[str, str, str]]:
    """질문에 나온 달력 주를 (이름, 시작, 끝)으로 계산한다."""
    found: list[tuple[str, str, str]] = []
    for m in _RELATIVE_WEEK.finditer(original):
        offset = _WEEK_OFFSETS[(m.group(1) or m.group(2) or m.group(0)).lower()]
        found.append((_WEEK_LABELS[offset], *_week(_monday(today) + timedelta(weeks=offset))))
    for m in _MONTH_WEEK.finditer(original):
        year, month, raw_nth = int(m.group(1) or today.year), int(m.group(2)), m.group(3)
        nth = None if raw_nth == "마지막" else _ORDINALS.get(raw_nth) or int(raw_nth)
        monday = _month_week(year, month, nth)
        if monday is not None:
            found.append((re.sub(r"\s+", " ", m.group(0)).strip(), *_week(monday)))
    return found


def rewrite_context(today: date, original: str) -> str:
    context = f"오늘 {today.isoformat()}."
    for label, start, end in dict.fromkeys(_weeks(today, original)):
        context += f" {label}는 {start}~{end}이다."
    return context


def rewrite_prompt(today: date, system_prompt: str, original: str) -> str:
    """직접 호출하는 도메인 시험과 도구용 기본 지시문."""
    return f"{rewrite_context(today, original)} {system_prompt}"


def rrf(
    lists: Sequence[tuple[Sequence[int], float]], tuning: SearchTuning = TUNING
) -> list[tuple[int, float]]:
    scores: dict[int, float] = {}
    for ranking, weight in lists:
        for rank, mid in enumerate(dict.fromkeys(ranking), 1):
            scores[mid] = scores.get(mid, 0.0) + weight / (tuning.rrf_k + rank)
    return sorted(scores.items(), key=lambda item: (-item[1], item[0]))


def fold_threads(items: Sequence[dict[str, object]]) -> list[dict[str, object]]:
    groups: dict[tuple[str, object], dict[str, object]] = {}
    for item in items:
        key = (
            ("thread", item["thread_id"]) if item.get("thread_id") is not None else ("mail", item["mail_id"])
        )
        if key not in groups:
            groups[key] = {**item, "thread_matches": [], "more_in_thread": 0}
        else:
            children = cast(list[dict[str, object]], groups[key]["thread_matches"])
            children.append(item)
            groups[key]["more_in_thread"] = len(children)
    return list(groups.values())


_MD_ESCAPE = re.compile(r"\\([\\`*_{}\[\]()#+\-.!|~<>])")
_MD_RULE = re.compile(r"[_*=~-]{4,}")
_MD_STRONG = re.compile(r"\*\*|__")


def plain_preview(text: str) -> str:
    """색인 원문(Markdown)의 표시용 기호를 뺀다. 이스케이프(`\\_`), 구분선(`____`), 굵게(`**`)."""
    text = _MD_ESCAPE.sub(r"\1", text)
    text = _MD_RULE.sub(" ", text)
    return re.sub(r"[ \t]{2,}", " ", _MD_STRONG.sub("", text))


def preview(text: str, terms: Sequence[str], length: int = TUNING.preview_chars) -> dict[str, object]:
    # 미리보기 칸에는 Markdown 기호가 그대로 보였다(2026-11-26 e2e). 기호를 뺀 글에서 위치를 센다.
    text = plain_preview(text)
    matches = sorted(
        {(m.start(), m.end()) for term in terms if term for m in re.finditer(re.escape(term), text, re.I)}
    )
    start = max(0, matches[0][0] - length // 3) if matches else 0
    end = min(len(text), start + length)
    return {
        "text": text[start:end],
        "start": start,
        "highlights": [[a - start, min(b, end) - start] for a, b in matches if start <= a < end],
    }


def recall_at_k(
    ranking: Sequence[int], answers: Sequence[int], k: int = 10, *, aliases: EvidenceAliases | None = None
) -> float:
    """명세의 hit recall: 정답 중 하나라도 있으면 1."""
    return float(bool(matched_ids(ranking[:k], set(answers), aliases)))


def reciprocal_rank(
    ranking: Sequence[int], answers: Sequence[int], *, aliases: EvidenceAliases | None = None
) -> float:
    expected = set(answers)
    return next(
        (1.0 / rank for rank, mid in enumerate(ranking, 1) if matched_ids((mid,), expected, aliases)), 0.0
    )


def all_recall_at_k(
    ranking: Sequence[int], answers: Sequence[int], k: int = 10, *, aliases: EvidenceAliases | None = None
) -> float:
    expected = set(answers)
    return float(bool(expected) and expected == matched_ids(ranking[:k], expected, aliases))


def coverage_at_k(
    ranking: Sequence[int], answers: Sequence[int], k: int = 10, *, aliases: EvidenceAliases | None = None
) -> float:
    expected = set(answers)
    return len(matched_ids(ranking[:k], expected, aliases)) / len(expected) if expected else 0.0


def thread_candidate_metrics(
    rows: Sequence[tuple[Sequence[int], Sequence[int]]],
    spans: Sequence[int],
    *,
    aliases: EvidenceAliases | None = None,
) -> dict[str, float]:
    cross_thread = [
        all_recall_at_k(ranking, answers, 5, aliases=aliases) if len(answers) == span else 0.0
        for (ranking, answers), span in zip(rows, spans, strict=True)
        if span >= 2
    ]
    return {
        "thread_hit_at_3": sum(recall_at_k(ranking, answers, 3, aliases=aliases) for ranking, answers in rows)
        / len(rows)
        if rows
        else 0.0,
        "thread_all_at_5": sum(cross_thread) / len(cross_thread) if cross_thread else 0.0,
    }


def metrics(
    rows: Sequence[tuple[str, Sequence[int], Sequence[int]]],
    *,
    spans: Sequence[int] | None = None,
    aliases: EvidenceAliases | None = None,
) -> dict[str, object]:
    if spans is not None and len(spans) != len(rows):
        raise ValueError("문항과 스레드 수의 개수가 다릅니다")

    def aggregate(values: Sequence[tuple[str, Sequence[int], Sequence[int]]]) -> dict[str, float | int]:
        count = len(values)
        return {
            "count": count,
            "recall_at_10": sum(recall_at_k(r, a, aliases=aliases) for _, r, a in values) / count
            if count
            else 0.0,
            "mrr": sum(reciprocal_rank(r, a, aliases=aliases) for _, r, a in values) / count
            if count
            else 0.0,
            "all_recall_at_10": sum(all_recall_at_k(r, a, aliases=aliases) for _, r, a in values) / count
            if count
            else 0.0,
            "coverage_at_10": sum(coverage_at_k(r, a, aliases=aliases) for _, r, a in values) / count
            if count
            else 0.0,
        }

    result: dict[str, object] = {
        **aggregate(rows),
        "by_type": {
            kind: aggregate([row for row in rows if row[0] == kind])
            for kind in sorted({row[0] for row in rows})
        },
        "multi": aggregate([row for row in rows if len(set(row[2])) >= 2]),
    }
    if spans is not None:
        result["cross_thread"] = aggregate([row for row, span in zip(rows, spans, strict=True) if span >= 2])
    return result


def tuning_summary(tuning: SearchTuning = TUNING) -> dict[str, object]:
    result = asdict(tuning)
    result["bm25"] = list(tuning.bm25)
    return result
