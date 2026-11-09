"""검색 정책과 평가 계산. 입출력과 모델 의존성이 없다."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import date
from typing import cast


@dataclass(frozen=True)
class SearchTuning:
    bm25: tuple[float, float, float, float] = (3.0, 1.0, 0.7, 0.5)
    rrf_k: int = 60
    variant_weight: float = 0.7
    candidates: int = 50
    vector_chunks: int = 200
    wider_chunks: int = 1000
    minimum_filtered: int = 10
    expansion_seeds: int = 10
    expansion_limit: int = 20
    rerank_limit: int = 30
    document_tokens: int = 500
    result_limit: int = 100
    page_size: int = 20
    preview_chars: int = 150
    rewrite_timeout: float = 8.0


TUNING = SearchTuning()
MAX_QUERY_LENGTH = 2000
MAX_VARIANTS = 3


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


def parse_rewrite(response: str | Mapping[str, object], original: str) -> Rewrite:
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
    return Rewrite(
        query, cleaned[:MAX_VARIANTS], parse_filters(filters) if isinstance(filters, Mapping) else Filters()
    )


def rewrite_prompt(today: date) -> str:
    return (
        f"오늘은 {today.isoformat()}이다. 메일 검색 질문을 JSON으로 변환하라. "
        '형식: {"query":"다듬은 검색어", "variants":["변형 질의"], '
        '"filters":{"from":null,"to":null,"people":[]}}. '
        "변형은 2~3개이며 한국어 질문이면 영어를, 영어 질문이면 한국어를 하나 포함한다. "
        "기간은 YYYY-MM-DD로 변환하며 질문에 없는 기간과 사람은 추측하지 않는다. JSON만 출력하라."
    )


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
