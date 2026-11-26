"""문항별 추적: 끝난 `qa eval` 보고서들을 다시 채점하지 않고 문항 번호로 묶는다.

문항 번호·유형·숫자·보고서 파일 이름만 다루고 질문·답·메일 글은 읽어 두지 않는다.
"""

import json
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mailmgr.features.qa.evaluation import question_correct

CLASSES = ("always_correct", "always_wrong", "flaky", "unjudged")


@dataclass
class QuestionTally:
    type: str
    correct: int = 0
    observed: int = 0
    answer_kind: str | None = None
    needs: tuple[str, ...] = ()

    @property
    def rate(self) -> float | None:
        return self.correct / self.observed if self.observed else None


@dataclass
class Group:
    files: list[str] = field(default_factory=list)
    questions: dict[str, QuestionTally] = field(default_factory=dict)
    observations: int = 0


def expand(patterns: Iterable[str]) -> list[Path]:
    """경로를 펼친다(`*`·`?`는 직접 펼친다). 맞는 파일이 없는 항목이 있으면 거부한다."""
    paths: list[Path] = []
    for pattern in patterns:
        path = Path(pattern)
        if any(ch in path.name for ch in "*?["):  # 파일 이름 부분만 펼친다.
            found = sorted(p for p in path.parent.glob(path.name) if p.is_file())
        else:
            found = [Path(pattern)] if Path(pattern).is_file() else []
        if not found:
            raise ValueError(pattern)
        paths.extend(p for p in found if p not in paths)
    return paths


def _read(path: Path) -> dict[str, tuple[str, bool | None, str | None, tuple[str, ...]]]:
    rows: dict[str, tuple[str, bool | None, str | None, tuple[str, ...]]] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        if not isinstance(row, dict):
            raise ValueError(path.name)
        qid, kind, score = row.get("id"), row.get("type"), row.get("score")
        if not isinstance(qid, str) or not isinstance(kind, str) or not isinstance(score, dict):
            raise ValueError(path.name)
        needs = tuple(str(n) for n in row.get("needs") or ())
        answer_kind = row.get("answer_kind")
        # 같은 번호는 마지막 줄을 쓴다.
        rows[qid] = (kind, question_correct(score), answer_kind, needs)
    return rows


def tally(paths: Sequence[Path]) -> Group:
    group = Group()
    for path in paths:
        group.files.append(path.name)
        for qid, (kind, correct, answer_kind, needs) in _read(path).items():
            entry = group.questions.setdefault(qid, QuestionTally(kind, answer_kind=answer_kind, needs=needs))
            if entry.type != kind:
                raise ValueError(qid)
            if correct is not None:
                entry.correct += int(correct)
                entry.observed += 1
                group.observations += 1
    return group


def classify(correct: int, observed: int) -> str:
    if not observed:
        return "unjudged"
    if correct == observed:
        return "always_correct"
    return "always_wrong" if correct == 0 else "flaky"


def _totals(entries: Iterable[QuestionTally]) -> dict[str, Any]:
    entries = list(entries)
    classes = dict.fromkeys(CLASSES, 0)
    for e in entries:
        classes[classify(e.correct, e.observed)] += 1
    return dict(
        questions=len(entries),
        observations=sum(e.observed for e in entries),
        expected_correct=sum(e.rate or 0.0 for e in entries),
        classes=classes,
    )


def summarize(group: Group) -> dict[str, Any]:
    kinds = sorted({e.type for e in group.questions.values()})
    answer_kinds = sorted({e.answer_kind for e in group.questions.values() if e.answer_kind})
    needs = sorted({need for e in group.questions.values() for need in e.needs})
    return dict(
        files=list(group.files),
        **_totals(group.questions.values()),
        by_type={k: _totals(e for e in group.questions.values() if e.type == k) for k in kinds},
        by_answer_kind={
            k: _totals(e for e in group.questions.values() if e.answer_kind == k) for k in answer_kinds
        },
        by_need={n: _totals(e for e in group.questions.values() if n in e.needs) for n in needs},
    )


def compare(base: Group, new: Group) -> dict[str, Any]:
    """두 묶음에서 모두 판정된 문항만 비교한다. 정답률이 오르면 얻음, 내리면 잃음."""
    for qid in base.questions.keys() & new.questions.keys():
        if base.questions[qid].type != new.questions[qid].type:
            raise ValueError(qid)
    gained: list[dict[str, Any]] = []
    lost: list[dict[str, Any]] = []
    by_type: dict[str, dict[str, float]] = {}
    compared = 0
    for qid in sorted(base.questions.keys() & new.questions.keys()):
        b, n = base.questions[qid], new.questions[qid]
        if b.rate is None or n.rate is None:
            continue
        compared += 1
        sums = by_type.setdefault(b.type, {"base": 0.0, "new": 0.0})
        sums["base"] += b.rate
        sums["new"] += n.rate
        if n.rate == b.rate:
            continue
        change = dict(
            id=qid,
            type=b.type,
            base=[b.correct, b.observed],
            new=[n.correct, n.observed],
            base_flaky=classify(b.correct, b.observed) == "flaky",
        )
        (gained if n.rate > b.rate else lost).append(change)
    only = sorted(base.questions.keys() ^ new.questions.keys())
    return dict(
        compared=compared,
        expected_delta=sum(v["new"] - v["base"] for v in by_type.values()),
        by_type=dict(sorted(by_type.items())),
        gained=gained,
        lost=lost,
        only_one_side=only,
    )


def per_question(groups: dict[str, Group]) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for name, group in groups.items():
        for qid, e in sorted(group.questions.items()):
            entry = result.setdefault(qid, {"type": e.type})
            entry[name] = {
                "correct": e.correct,
                "observed": e.observed,
                "class": classify(e.correct, e.observed),
            }
    return result
