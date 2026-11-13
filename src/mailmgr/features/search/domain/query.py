"""검색 정책과 평가 계산. 입출력과 모델 의존성이 없다."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import date, timedelta
from typing import cast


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
_LAST_WEEK_EXPRESSION = re.compile(r"지난\s*주|\blast\s+week\b", re.I)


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
    # 모델이 명시한 달력 주와 모순되는 날짜를 돌려주는 경우만 바로잡는다.
    # 여러 기간을 비교하거나 범위를 확장하는 질문은 모델 해석을 보존한다.
    if (
        today is not None
        and isinstance(raw.get("filters"), Mapping)
        and _LAST_WEEK_EXPRESSION.search(original)
        and not re.search(
            r"이번|다음|지난\s*달|비교|대비|이후|이전|부터|까지|\d+\s*(월|일)|\d{4}[-./]|[월화수목금토일]요일"
            r"|\b(this|next|after|before|since|until|monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b",
            original,
            re.I,
        )
    ):
        start, end = _last_week(today)
        parsed_filters = Filters(start, end, parsed_filters.people)
    return Rewrite(query, cleaned[:MAX_VARIANTS], parsed_filters)


def _last_week(today: date) -> tuple[str, str]:
    monday = today - timedelta(days=today.weekday())
    return (monday - timedelta(days=7)).isoformat(), (monday - timedelta(days=1)).isoformat()


def rewrite_context(today: date, original: str) -> str:
    context = f"오늘 {today.isoformat()}."
    if _LAST_WEEK_EXPRESSION.search(original):
        last_start, last_end = _last_week(today)
        context += f" 지난주는 {last_start}~{last_end}이다."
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


def preview(text: str, terms: Sequence[str], length: int = TUNING.preview_chars) -> dict[str, object]:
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


def recall_at_k(ranking: Sequence[int], answers: Sequence[int], k: int = 10) -> float:
    """명세의 hit recall: 정답 중 하나라도 있으면 1."""
    return float(bool(set(ranking[:k]) & set(answers)))


def reciprocal_rank(ranking: Sequence[int], answers: Sequence[int]) -> float:
    expected = set(answers)
    return next((1.0 / rank for rank, mid in enumerate(ranking, 1) if mid in expected), 0.0)


def metrics(rows: Sequence[tuple[str, Sequence[int], Sequence[int]]]) -> dict[str, object]:
    def aggregate(values: Sequence[tuple[str, Sequence[int], Sequence[int]]]) -> dict[str, float | int]:
        count = len(values)
        return {
            "count": count,
            "recall_at_10": sum(recall_at_k(r, a) for _, r, a in values) / count if count else 0.0,
            "mrr": sum(reciprocal_rank(r, a) for _, r, a in values) / count if count else 0.0,
        }

    return {
        **aggregate(rows),
        "by_type": {
            kind: aggregate([row for row in rows if row[0] == kind])
            for kind in sorted({row[0] for row in rows})
        },
    }


def tuning_summary(tuning: SearchTuning = TUNING) -> dict[str, object]:
    result = asdict(tuning)
    result["bm25"] = list(tuning.bm25)
    return result
