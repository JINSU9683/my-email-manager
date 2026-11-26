"""요약·정리 문항의 정답 형식, 사실 단위와 요점 지표."""

import json
import re
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from typing import Any

from mailmgr.features.qa.domain.answer import Citation
from mailmgr.features.qa.evaluation_text import CITATION_LINK, judge_json, normalize, strip_citations

SUMMARY_TYPES = frozenset({"thread_summary", "vehicle_digest"})
# 합격: 전체 요점 75% 이상, 필수 요점 50% 미만은 과락, 틀린 요점 0개(2026-11-19 사용자 결정).
PASS_COVERAGE = 0.75
PASS_REQUIRED_COVERAGE = 0.5
# 목록 문항: 정답 메일의 80% 이상(3통 이하면 전부). 표 문항: 칸 75% 이상.
PASS_LIST_RECALL = 0.8
LIST_ALL_UP_TO = 3
ANSWER_KINDS = frozenset({"fact", "points", "mail_list", "people_list", "table"})
SUMMARY_KINDS = ANSWER_KINDS - {"fact"}
_LOCATIONS = frozenset(
    {"body", "table", "image", "attachment", "new_body", "quote", "quoted", "quoted_image", "link"}
    | {"vehicle_context", "image_only", "inline_reply", "merged"}
)
_FORBIDDEN_KINDS = frozenset(
    {"old_value", "reversed", "other_vehicle", "out_of_scope", "noise", "wrong_person"}
    | {"other_meaning", "not_decided", "out_of_period", "other_topic"}
)
_LINK = r"\[\d+\]\(#cite-(\d+)(?:-\d+)?\)"
_LINK_GROUP = re.compile(rf"{_LINK}(?:[\s,，]*{_LINK})*")
_CITE_NUMBER = re.compile(_LINK)
_SECTION = re.compile(r"(?:#{1,6}\s+|[-+*]\s+)?\s*\[[^\[\]]+\]\s*")
_PUNCTUATION = re.compile(r"[.,;:!?。、，；：！？…)\]}\"'”’」』》〉]+")


@dataclass(frozen=True)
class SummaryPoint:
    text: str
    required: bool
    keywords: tuple[str, ...]
    mail_ids: tuple[int, ...]


@dataclass(frozen=True)
class ForbiddenPoint:
    text: str
    kind: str


@dataclass(frozen=True)
class SummarySpec:
    points: tuple[SummaryPoint, ...]
    forbidden: tuple[ForbiddenPoint, ...]
    mode: str = "points"


def parse_forbidden(items: object) -> tuple[ForbiddenPoint, ...]:
    if not isinstance(items, list):
        raise ValueError
    parsed = []
    for item in items:
        if (
            item["kind"] not in _FORBIDDEN_KINDS
            or not isinstance(item["text"], str)
            or not item["text"].strip()
        ):
            raise ValueError
        parsed.append(ForbiddenPoint(item["text"], item["kind"]))
    return tuple(parsed)


def _text_list(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) and item.strip() for item in value)


def load_summary_spec(
    raw: dict[str, Any], resolve_mail: Callable[[str], int], mode: str | None = None
) -> SummarySpec:
    """`points` 칸이 있는 문항(요점·표). `mode`는 v1.2의 `answer_kind`이고, 없으면 v1.1 요약·정리 형식이다."""

    def text(value: object) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ValueError
        return value

    def evidence(entries: object) -> tuple[int, ...]:
        if not isinstance(entries, list) or not entries:
            raise ValueError
        ids = []
        for entry in entries:
            if entry["location"] not in _LOCATIONS:
                raise ValueError
            ids.append(resolve_mail(text(entry["message_id"])))
        return tuple(dict.fromkeys(ids))

    if mode is None:
        text(raw["answer"])
        if not _text_list(raw["must_contain"]) or not raw["must_contain"]:
            raise ValueError
        evidence(raw["evidence"])
    if mode is None and "scope" in raw:
        scope = raw["scope"]
        if raw["type"] != "vehicle_digest" or not isinstance(scope, dict) or not _text_list(scope["aliases"]):
            raise ValueError
        text(scope["vehicle"])
        text(scope["code"])
    points = raw["points"]
    if not isinstance(points, list) or not points:
        raise ValueError

    parsed_points = []
    for point in points:
        keywords = point["keywords"]
        required = point["required"]
        if not isinstance(required, bool) or not _text_list(keywords) or not keywords:
            raise ValueError
        parsed_points.append(
            SummaryPoint(text(point["text"]), required, tuple(keywords), evidence(point["evidence"]))
        )
    if not any(point.required for point in parsed_points):
        raise ValueError

    forbidden = parse_forbidden(raw["forbidden"] if mode is None else raw.get("forbidden", []))
    return SummarySpec(tuple(parsed_points), forbidden, mode or "points")


@dataclass(frozen=True)
class SummaryUnit:
    n: int
    text: str
    mail_ids: tuple[int, ...]
    direct_ids: tuple[int, ...] = ()
    """조회 결과 묶음(`query`) 인용을 뺀, 이 줄이 직접 가리킨 메일."""


def content_lines(answer: str) -> Iterator[str]:
    for line in answer.splitlines():
        if not _SECTION.fullmatch(re.sub(r"\*\*|__|`", "", line.strip())):
            yield line


def split_units(answer: str, citations: Sequence[Citation]) -> list[SummaryUnit]:
    sources = {c.number: {*c.mail_ids, *(() if c.mail_id is None else (c.mail_id,))} for c in citations}
    direct = {c.number: sources[c.number] for c in citations if c.kind != "query"}
    units: list[SummaryUnit] = []

    def add(line: str) -> None:
        unlinked = CITATION_LINK.sub("", _LINK_GROUP.sub("", line))
        text = re.sub(r"\s+([.,;:!?。、，；：！？])", r"\1", unlinked).strip()
        if not text or not strip_citations(text) or _PUNCTUATION.fullmatch(text):
            return
        numbers = [int(match[1]) for match in _CITE_NUMBER.finditer(line)]
        ids = {mid for n in numbers for mid in sources.get(n, ())}
        cited = {mid for n in numbers for mid in direct.get(n, ())}
        units.append(SummaryUnit(len(units) + 1, text, tuple(sorted(ids)), tuple(sorted(cited))))

    for line in content_lines(answer):
        groups = list(_LINK_GROUP.finditer(line))
        if len(groups) < 2:
            add(line)
            continue
        start = 0
        for group in groups:
            tail = _PUNCTUATION.match(line, group.end())
            end = tail.end() if tail else group.end()
            add(line[start:end])
            start = end
        add(line[start:])
    return units


@dataclass(frozen=True)
class SummaryRequest:
    question: str
    points: dict[int, SummaryPoint]
    forbidden: tuple[ForbiddenPoint, ...]
    units: tuple[SummaryUnit, ...]

    def prompt_input(self) -> str:
        return json.dumps(
            dict(
                question=self.question,
                points=[dict(n=n, text=p.text) for n, p in self.points.items()],
                forbidden=[dict(n=n, text=f.text, kind=f.kind) for n, f in enumerate(self.forbidden, 1)],
                units=[dict(n=u.n, text=strip_citations(u.text)) for u in self.units],
            ),
            ensure_ascii=False,
        )


@dataclass(frozen=True)
class SummaryJudgement:
    points: dict[int, int | None]
    forbidden: dict[int, bool]


SummaryJudge = Callable[[SummaryRequest], SummaryJudgement | None]


def parse_summary_judgement(text: str, request: SummaryRequest) -> SummaryJudgement:
    def items(key: str, expected: set[int], fields: set[str]) -> dict[int, dict[str, Any]]:
        if not isinstance(value, dict) or not isinstance(value.get(key), list):
            raise ValueError("invalid_summary_judgement")
        indexed: dict[int, dict[str, Any]] = {}
        unsent = False
        for item in value[key]:
            if not isinstance(item, dict) or set(item) != fields or type(item["n"]) is not int:
                raise ValueError("invalid_summary_judgement")
            n = item["n"]
            if n in indexed:
                # 같은 항목을 되풀이한 것은 읽고, 값이 다른 중복은 어느 쪽인지 알 수 없다.
                if indexed[n] != item:
                    raise ValueError("invalid_summary_judgement")
                continue
            if n not in expected:
                unsent = True
                continue
            indexed[n] = item
        # 보내지 않은 번호는 보낸 번호를 모두 적었을 때만 무시한다. 보낸 번호가 빠졌으면 번호를 새로 매겼을
        # 수 있어 어느 요점의 판정인지 알 수 없다(2026-11-26 네모트론: 보낸 요점이 없어도 1~N을 지어 적음).
        if unsent and set(indexed) != expected:
            raise ValueError("invalid_summary_judgement")
        # 작은 채점 모델은 다룬 요점만 적는 일이 잦다. 빠진 항목은 "아님"으로 읽는다.
        return indexed

    value = judge_json(text)
    points = items("points", set(request.points), {"n", "covered", "line"})
    forbidden = items("forbidden", set(range(1, len(request.forbidden) + 1)), {"n", "asserted"})
    lines = {unit.n for unit in request.units}
    for item in points.values():
        if not isinstance(item["covered"], bool) or (
            item["line"] is not None and type(item["line"]) is not int
        ):
            raise ValueError("invalid_summary_judgement")
    if not all(isinstance(item["asserted"], bool) for item in forbidden.values()):
        raise ValueError("invalid_summary_judgement")

    def line(n: int) -> int | None:
        item = points.get(n)
        # 범위 밖 줄을 단 요점은 어느 단위가 다뤘는지 알 수 없으므로 다루지 않은 것으로 본다.
        return item["line"] if item and item["covered"] and item["line"] in lines else None

    return SummaryJudgement(
        {n: line(n) for n in request.points},
        {
            n: bool(forbidden[n]["asserted"]) if n in forbidden else False
            for n in range(1, len(request.forbidden) + 1)
        },
    )


def keyword_lines(spec: SummarySpec, units: Sequence[SummaryUnit]) -> dict[int, int]:
    """모델 없이 정해지는 요점. 목록 문항은 그 메일을 직접 인용한 줄, 나머지는 핵심 낱말이 있는 줄."""
    if spec.mode == "mail_list":
        cited = {
            n: next((u.n for u in units if set(point.mail_ids) & set(u.direct_ids)), None)
            for n, point in enumerate(spec.points, 1)
        }
        return {n: line for n, line in cited.items() if line is not None}
    texts = [(unit.n, normalize(unit.text)) for unit in units]
    matched = {}
    for n, point in enumerate(spec.points, 1):
        keywords = tuple(normalize(k) for k in point.keywords)
        if not keywords:
            continue
        line = next((line for line, text in texts if all(keyword in text for keyword in keywords)), None)
        if line is not None:
            matched[n] = line
    return matched


def summary_metrics(
    spec: SummarySpec, units: Sequence[SummaryUnit], lines: dict[int, int | None], asserted: dict[int, bool]
) -> dict[str, Any]:
    sources = {unit.n: set(unit.mail_ids) for unit in units}
    required = sum(point.required for point in spec.points)
    optional = len(spec.points) - required
    required_covered = optional_covered = cited = 0
    for n, point in enumerate(spec.points, 1):
        line = lines.get(n)
        if line is not None:
            required_covered += int(point.required)
            optional_covered += int(not point.required)
            cited += bool(sources[line].intersection(point.mail_ids))
    covered = required_covered + optional_covered
    wrong = sum(asserted.values())
    coverage = covered / len(spec.points)
    required_coverage = required_covered / required
    if spec.mode == "mail_list":
        total = len(spec.points)
        enough = covered == total if total <= LIST_ALL_UP_TO else coverage >= PASS_LIST_RECALL
    elif spec.mode == "people_list":
        enough = covered == len(spec.points)
    elif spec.mode == "table":
        enough = coverage >= PASS_COVERAGE
    else:
        enough = coverage >= PASS_COVERAGE and required_coverage >= PASS_REQUIRED_COVERAGE
    return dict(
        summary_passed=enough and wrong == 0,
        summary_required_all=required_covered == required,
        summary_coverage=coverage,
        summary_required_coverage=required_coverage,
        summary_optional_coverage=optional_covered / optional if optional else None,
        summary_wrong_points=wrong,
        summary_covered_points=covered,
        summary_cited_points=cited,
        summary_citation_accuracy=cited / covered if covered else None,
    )
