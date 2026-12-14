"""`mailmgr qa track`: 끝난 답변 평가 보고서를 문항별로 묶어 보인다(측정 전용, 저장 없음)."""

import json
import sys
from collections import defaultdict
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from mailmgr.features.qa import tracking

_CLASS_LABELS = {
    "always_correct": "늘 맞음",
    "always_wrong": "늘 틀림",
    "flaky": "흔들림",
    "unjudged": "판정 없음",
}
_GROUP_LABELS = {"report": "보고서", "base": "기준", "new": "새"}


def _classes(totals: dict[str, Any]) -> str:
    return " · ".join(f"{_CLASS_LABELS[k]} {v}" for k, v in totals["classes"].items())


def _ids_by_type(group: tracking.Group, cls: str) -> list[str]:
    by_type: dict[str, list[str]] = defaultdict(list)
    for qid, e in sorted(group.questions.items()):
        if tracking.classify(e.correct, e.observed) == cls:
            by_type[e.type].append(qid)
    return [f"{kind} {', '.join(ids)}" for kind, ids in sorted(by_type.items())]


def _expected(totals: dict[str, Any]) -> str:
    """기대 정답. 옛 모름 규칙(unknown만 맞음)으로 세면 다를 때 괄호로 함께 보인다(2026-12-14)."""
    new, old = totals["expected_correct"], totals["expected_correct_old_unknown"]
    return f"{new:.2f}" + (f"(옛 모름 규칙 {old:.2f})" if abs(new - old) > 1e-9 else "")


def _print_group(name: str, group: tracking.Group, summary: dict[str, Any]) -> None:
    print(
        f"묶음 {_GROUP_LABELS[name]}: 파일 {len(summary['files'])} · 문항 {summary['questions']} · "
        f"판정된 관측 {summary['observations']} · 기대 정답 {_expected(summary)}"
    )
    print(f"  {_classes(summary)}")
    for kind, totals in summary["by_type"].items():
        expected = _expected(totals)
        print(f"  유형 {kind}: 문항 {totals['questions']} · 기대 정답 {expected} · {_classes(totals)}")
    for label, key in (("답 모양", "by_answer_kind"), ("needs", "by_need")):
        for kind, totals in summary[key].items():
            expected = _expected(totals)
            print(f"  {label} {kind}: 문항 {totals['questions']} · 기대 정답 {expected}")
    for cls in ("always_wrong", "flaky"):
        for line in _ids_by_type(group, cls):
            print(f"  {_CLASS_LABELS[cls]}: {line}")


def _change(c: dict[str, Any]) -> str:
    mark = ", 기준에서도 흔들림" if c["base_flaky"] else ""
    return (
        f"{c['id']}({c['type']}, 기준 {c['base'][0]}/{c['base'][1]} → 새 {c['new'][0]}/{c['new'][1]}{mark})"
    )


def _print_compare(result: dict[str, Any]) -> None:
    print(
        f"비교(새 − 기준): 두 묶음 모두 판정된 문항 {result['compared']} · "
        f"기대 정답 차이 {result['expected_delta']:+.2f}"
        + (
            f"(옛 모름 규칙 {old:+.2f})"
            if abs((old := result["expected_delta_old_unknown"]) - result["expected_delta"]) > 1e-9
            else ""
        )
    )
    for kind, sums in result["by_type"].items():
        delta = sums["new"] - sums["base"]
        if delta:
            print(f"  유형 {kind}: 기준 {sums['base']:.2f} → 새 {sums['new']:.2f} ({delta:+.2f})")
    for key, label in (("gained", "얻음"), ("lost", "잃음")):
        changes = result[key]
        flaky = sum(c["base_flaky"] for c in changes)
        print(f"  {label} {len(changes)}(기준에서도 흔들림 {flaky})")
        for c in changes:
            print(f"    {_change(c)}")
    if result["only_one_side"]:
        print(f"  한쪽 묶음에만 있는 문항 {len(result['only_one_side'])}")


def track_command(
    reports: Sequence[str], base: Sequence[str], new: Sequence[str], json_path: Path | None
) -> int:
    try:
        if reports:
            groups = {"report": tracking.tally(tracking.expand(reports))}
        else:
            groups = {
                "base": tracking.tally(tracking.expand(base)),
                "new": tracking.tally(tracking.expand(new)),
            }
        summaries = {name: tracking.summarize(group) for name, group in groups.items()}
        compared = tracking.compare(groups["base"], groups["new"]) if "base" in groups else None
    except (OSError, ValueError) as exc:
        print(f"보고서를 읽지 못했습니다: {exc}", file=sys.stderr)
        return 1
    for name, group in groups.items():
        _print_group(name, group, summaries[name])
    if compared is not None:
        _print_compare(compared)
    if json_path is not None:
        payload: dict[str, Any] = {"groups": summaries, "per_question": tracking.per_question(groups)}
        if compared is not None:
            payload["compare"] = compared
        json_path.parent.mkdir(parents=True, exist_ok=True)
        json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0
