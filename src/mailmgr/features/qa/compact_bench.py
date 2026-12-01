"""압축 실험: 실제 대화를 모사한 시나리오로 대화 압축(자동·수동)과 요약 품질을 잰다.

시나리오 하나는 질문 여러 턴과 압축 조건(자동 시점 % 또는 수동 압축 위치·지시문), 압축 뒤 마지막 탐침 질문
(기존 qa 문항과 같은 채점 정보), 요약에 남아야 할 사실(`must_keep`)과 사실로 남으면 안 되는 것(`must_not`)을
담는다. 탐침은 답변 평가와 같은 방식으로 채점하고, 요약 글은 키워드 묶음으로 검사한다.
"""

import json
import re
import sqlite3
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from statistics import mean
from typing import Any

from mailmgr.features.qa import evaluation
from mailmgr.features.qa.compact import Compaction
from mailmgr.features.qa.domain.context import Turn
from mailmgr.features.qa.evaluation_text import normalize
from mailmgr.features.qa.graph import RunResult
from mailmgr.features.qa.runner import error_code
from mailmgr.features.qa.skills import SKILL_BANNER, SKILL_MESSAGE_KEY
from mailmgr.features.qa.transcript import Dialogue, EvaluationHistory

KINDS = range(1, 10)
# 이 말이 같은 줄에 있으면 사실로 옮긴 것이 아니라 확인 안 됨·모름으로 옮긴 것으로 본다.
HEDGES = (
    "확인 안",
    "확인되지",
    "확인하지 못",
    "확인 못",
    "미확인",
    "모름",
    "모른다",
    "모르",
    "불확실",
    "추정",
    "근거 없",
    "근거 확인 안",
    "알 수 없",
    "찾지 못",
    "못 찾",
    "없었",
    "없음",
    "없다",
    "없고",
    "미정",
    "정해지지",
    "결정되지",
    "회신이 없",
    "않음",
    "않는",
    "않다",
    "않습",
    "해당하지",
)
CITE = re.compile(r"\[(\d+)\]")


@dataclass(frozen=True)
class KeywordFact:
    """키워드 묶음: 항목이 모두 있어야 한다. 항목 하나는 같은 뜻의 다른 표기 목록(그중 하나만 있으면 됨)."""

    fact: str
    keywords: tuple[tuple[str, ...], ...]


@dataclass(frozen=True)
class Scenario:
    id: str
    kind: int
    question: evaluation.Question
    auto_compact_pct: int | None
    manual_after: int | None
    instructions: str
    must_keep: tuple[KeywordFact, ...]
    must_not: tuple[KeywordFact, ...]
    skills: tuple[str, ...]
    fits_window: bool
    reflect_keep: tuple[str, ...] = ()
    reflect_drop: tuple[str, ...] = ()
    # 압축 밖의 질문 제한 덮어쓰기(예: 근거 방식 direct).
    limits: Mapping[str, Any] = field(default_factory=dict)


def _alternatives(raw: Any) -> tuple[str, ...]:
    values = tuple(str(v) for v in (raw if isinstance(raw, list) else [raw]) if str(v).strip())
    if not values:
        raise ValueError
    return values


def _facts(raw: Any) -> tuple[KeywordFact, ...]:
    facts = []
    for value in raw or ():
        keywords = tuple(_alternatives(k) for k in value["keywords"])
        if not keywords:
            raise ValueError
        facts.append(KeywordFact(str(value.get("fact", "")), keywords))
    return tuple(facts)


LIMIT_KEYS = {"evidence_mode": str, "max_calls": int, "time_limit_s": int, "parallel_subagents": str}


def _limits(raw: Any) -> dict[str, Any]:
    if raw is None:
        return {}
    if not isinstance(raw, dict) or not set(raw) <= set(LIMIT_KEYS):
        raise ValueError
    return {key: LIMIT_KEYS[key](value) for key, value in raw.items()}


def load_scenarios(conn: sqlite3.Connection, paths: Sequence[Path], *, at: str = "final") -> list[Scenario]:
    """시나리오 파일(목록)을 읽는다. 탐침의 합성 메일 ID는 파일 옆 messages.jsonl로 푼다."""
    scenarios: list[Scenario] = []
    seen: set[str] = set()
    for path in paths:
        current = ""
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(payload, list):
                raise ValueError
            for raw in payload:
                sid, kind = raw["id"], int(raw["kind"])
                current = str(sid)
                if not isinstance(sid, str) or not sid or sid in seen or kind not in KINDS:
                    raise ValueError
                seen.add(sid)
                turns = [str(t) for t in raw["turns"]]
                if not turns or not all(t.strip() for t in turns):
                    raise ValueError
                probe = raw["probe"]
                [loaded] = evaluation.load_qa_payload(
                    [{**probe, "id": sid, "type": probe.get("type", "compact_probe")}],
                    path.parent,
                    conn,
                    at=at,
                )
                question = evaluation.Question(
                    sid,
                    loaded.type,
                    (*(evaluation.QuestionTurn(t) for t in turns), loaded.turns[-1]),
                    loaded.summary,
                    loaded.needs,
                )
                compact = raw.get("compact") or {}
                pct = compact.get("auto_compact_pct")
                after = compact.get("manual_after")
                if pct is not None and not 1 <= int(pct) <= 100:
                    raise ValueError
                if after is not None and not 1 <= int(after) <= len(turns):
                    raise ValueError
                if pct is None and after is None:
                    raise ValueError
                scenarios.append(
                    Scenario(
                        sid,
                        kind,
                        question,
                        int(pct) if pct is not None else None,
                        int(after) if after is not None else None,
                        str(compact.get("instructions", "")),
                        _facts(raw.get("must_keep")),
                        _facts(raw.get("must_not")),
                        tuple(str(s) for s in raw.get("skills", ())),
                        bool(raw.get("fits_window", True)),
                        tuple(str(k) for k in compact.get("keep", ())),
                        tuple(str(k) for k in compact.get("drop", ())),
                        _limits(raw.get("limits")),
                    )
                )
        except evaluation.QaFileError as exc:
            raise ValueError(f"압축 시나리오 파일을 확인하세요 ({current}: {exc})") from None
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            where = f" ({current} 형식 오류)" if current else ""
            raise ValueError(f"압축 시나리오 파일을 확인하세요{where}") from None
    return scenarios


def has_all(text: str, keywords: Iterable[str | Sequence[str]]) -> bool:
    haystack = normalize(text)
    groups = [(item,) if isinstance(item, str) else item for item in keywords]
    return all(any(normalize(k) in haystack for k in group) for group in groups)


def kept(summary: str, facts: Sequence[KeywordFact]) -> list[bool]:
    return [has_all(summary, fact.keywords) for fact in facts]


def asserted(summary: str, facts: Sequence[KeywordFact]) -> list[bool]:
    """사실로 옮겼는가: 키워드가 모두 한 줄에 있고 그 줄에 확인 안 됨·모름 표현이 없다."""
    lines = [line for line in summary.splitlines() if line.strip()]
    return [
        any(has_all(line, fact.keywords) and not any(h in line for h in HEDGES) for line in lines)
        for fact in facts
    ]


def unknown_refs(summary: str, numbers: set[int]) -> int:
    return len({int(n) for n in CITE.findall(summary)} - numbers)


def ledger_numbers(dialogue: Dialogue) -> set[int]:
    state = dialogue.ledger_state or {}
    return {
        int(entry["number"])
        for kind in ("evidence", "images")
        for entry in state.get(kind, ())
        if "number" in entry
    }


def skill_bodies(dialogue: Dialogue) -> Counter[str]:
    """지금 대화에 든 스킬 본문 수(다시 넣은 본문과 read_skill 결과)."""
    counts: Counter[str] = Counter()
    calls: dict[str, str] = {}
    for entry in dialogue.messages:
        message = entry.value
        for call in getattr(message, "tool_calls", None) or ():
            if call["name"] == "read_skill" and call.get("id"):
                calls[call["id"]] = str(call["args"].get("name", ""))
        if name := message.response_metadata.get(SKILL_MESSAGE_KEY):
            counts[str(name)] += 1
        elif message.type == "tool" and message.text.startswith(SKILL_BANNER):
            counts[calls.get(getattr(message, "tool_call_id", ""), "?")] += 1
    return counts


def _compaction_row(turn: int, record: Compaction) -> dict[str, Any]:
    return dict(
        turn=turn,
        trigger=record.trigger,
        method=record.method,
        reason=record.reason,
        truncated=record.truncated,
        before=record.before,
        after=record.after,
        seconds=round(record.seconds, 2),
        tokens=record.tokens.as_dict(),
        instructions=record.instructions,
        summary=record.summary,
    )


def compaction_metrics(
    scenario: Scenario, compactions: Sequence[Mapping[str, Any]], dialogue: Dialogue
) -> dict[str, Any]:
    """요약 글 검사: 마지막 요약 기준 must_keep·must_not, 모든 요약의 장부 밖 번호, 스킬 본문 중복."""
    numbers = ledger_numbers(dialogue)
    bodies = skill_bodies(dialogue)
    methods = Counter(c["method"] for c in compactions)
    last = compactions[-1]["summary"] if compactions else None
    manual = [c for c in compactions if c["trigger"] == "manual"]
    followed = None
    if manual and (scenario.reflect_keep or scenario.reflect_drop):
        text = manual[-1]["summary"]
        followed = has_all(text, scenario.reflect_keep) and not any(
            normalize(k) in normalize(text) for k in scenario.reflect_drop
        )
    keep_flags = kept(last, scenario.must_keep) if last is not None else []
    not_flags = asserted(last, scenario.must_not) if last is not None else []
    return dict(
        compaction_count=len(compactions),
        compacted=bool(compactions),
        methods=dict(methods),
        fallback_reasons=[c["reason"] for c in compactions if c["reason"]],
        truncated=sum(bool(c.get("truncated")) for c in compactions),
        summary_tokens=sum(c["tokens"]["output"] for c in compactions),
        summary_input_tokens=sum(c["tokens"]["input"] for c in compactions),
        summary_cached_tokens=sum(c["tokens"]["cached_input"] for c in compactions),
        summary_seconds=round(sum(c["seconds"] for c in compactions), 2),
        must_keep=keep_flags,
        must_keep_rate=sum(keep_flags) / len(keep_flags) if keep_flags else None,
        must_not=not_flags,
        must_not_violations=sum(not_flags) if last is not None else None,
        unknown_refs=sum(unknown_refs(c["summary"], numbers) for c in compactions) if compactions else None,
        skill_duplicates=sum(1 for count in bodies.values() if count > 1),
        skills_present=[name for name in scenario.skills if bodies.get(name)],
        instructions_followed=followed,
    )


def answer_scenario(
    scenario: Scenario,
    run_once: Callable[[str, Sequence[Turn]], RunResult],
    compact_once: Callable[[Sequence[Turn], str], Compaction],
    stopped: Callable[[], bool],
    *,
    no_compact: bool,
) -> dict[str, Any] | None:
    if no_compact or scenario.auto_compact_pct is None:
        auto = dict(auto_compact=False, auto_compact_pct=100)
    else:
        auto = dict(auto_compact=True, auto_compact_pct=scenario.auto_compact_pct)
    limits = {**scenario.limits, **auto}
    history = EvaluationHistory(limits)
    dialogue = history.dialogue
    compactions: list[dict[str, Any]] = []
    manual_error: list[str] = []
    # 턴을 마칠 때 마지막 메인 호출이 잰 문맥 토큰(압축 시점 고르기용).
    contexts: list[int | None] = []

    def collect(turn: int) -> None:
        for record in dialogue.compactions[len(compactions) :]:
            compactions.append(_compaction_row(turn, record))

    def after_turn(turn: int) -> None:
        collect(turn)
        measured = dialogue.measurement
        contexts.append(measured.context.tokens if measured is not None else None)
        if no_compact or scenario.manual_after != turn or stopped():
            return
        try:
            compact_once(history, scenario.instructions)
        except InterruptedError:
            raise
        except Exception as exc:
            manual_error.append(error_code(exc))
        collect(turn)

    row = evaluation.answer_question(
        scenario.question, run_once, stopped, history=history, after_turn=after_turn
    )
    if row is None:
        return None
    collect(len(row.get("turns", ())))
    row.update(
        scenario=scenario.id,
        kind=scenario.kind,
        mode="no_compact" if no_compact else "compact",
        limits=limits,
        compactions=compactions,
        context_tokens=contexts,
        manual_error=manual_error[0] if manual_error else None,
        **compaction_metrics(scenario, compactions, dialogue),
    )
    return row


def answer_all(
    scenarios: Sequence[Scenario],
    run_once: Callable[[str, Sequence[Turn]], RunResult],
    compact_once: Callable[[Sequence[Turn], str], Compaction],
    *,
    repeat: int,
    prompt: str,
    no_compact: bool,
    report: Path,
    resume: bool = False,
    lanes: evaluation.AnswerLanes | None = None,
    cancel_running: Callable[[], None] = lambda: None,
) -> evaluation.AnswerBatch:
    by_id = {s.id: s for s in scenarios}
    settings = dict(repeat=repeat, prompt=prompt, mode="no_compact" if no_compact else "compact")

    def restore(q: evaluation.Question, row: dict[str, Any]) -> bool:
        if (
            row.get("questions") != [t.question for t in q.turns]
            or row.get("prompt") != prompt
            or row.get("mode") != settings["mode"]
        ):
            raise ValueError("압축 실험 보고서의 시나리오 또는 조건이 현재 실행과 다릅니다")
        return False

    def answer(q: evaluation.Question, stopping: Callable[[], bool]) -> dict[str, Any] | None:
        return answer_scenario(by_id[q.id], run_once, compact_once, stopping, no_compact=no_compact)

    def prepare(q: evaluation.Question, row: dict[str, Any]) -> None:
        row.update(questions=[t.question for t in q.turns], repeat=repeat, prompt=prompt)
        if q.turns[-1].answer_kind:
            row["answer_kind"] = q.turns[-1].answer_kind
        if q.turns[-1].must_contain:
            row["must_contain"] = list(q.turns[-1].must_contain)

    selected = [s.question for s in scenarios if not no_compact or s.fits_window]
    return evaluation.collect_answers(
        selected,
        answer,
        restore,
        prepare_report=prepare,
        settings=settings,
        report=report,
        resume=resume,
        lanes=lanes,
        cancel_running=cancel_running,
    )


def probe_points_rate(row: Mapping[str, Any]) -> float | None:
    """탐침 항목 충족률: 요점·목록 문항은 덮은 요점 비율, 사실 문항은 정답 핵심 문자열 비율."""
    points = row.get("summary_points")
    if points:
        return sum(bool(p.get("covered")) for p in points) / len(points)
    must = row.get("must_contain")
    turns = row.get("turns") or ()
    if must and turns:
        answer = normalize(turns[-1].get("answer_md", ""))
        return sum(normalize(str(m)) in answer for m in must) / len(must)
    return None


def _rate(values: Iterable[Any]) -> float | None:
    present = [float(v) for v in values if v is not None]
    return mean(present) if present else None


def metrics(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """요약 표. 실행 실패 줄은 원인별로 따로 세고, 압축이 한 번도 없던 줄은 압축 지표에서 뺀다."""
    failed = [r for r in rows if r["score"].get("failed")]
    ran = [r for r in rows if not r["score"].get("failed")]
    compact_mode = any(r.get("mode") == "compact" for r in rows)
    scored = [r for r in ran if r.get("compacted")] if compact_mode else ran
    compactions = [c for r in scored for c in r.get("compactions", ())]
    tokens_in = sum(c["tokens"]["input"] for c in compactions)
    return dict(
        rows=len(rows),
        failed=len(failed),
        failure_reasons=dict(Counter(str(r.get("error") or r.get("manual_error")) for r in failed)),
        not_compacted=sum(1 for r in ran if not r.get("compacted")) if compact_mode else None,
        scored=len(scored),
        probe_correct_rate=_rate(evaluation.question_correct(r["score"]) for r in scored),
        probe_points_rate=_rate(probe_points_rate(r) for r in scored),
        citation_rate=_rate(r["score"].get("citation_correct") for r in scored),
        must_keep_rate=_rate(r.get("must_keep_rate") for r in scored) if compact_mode else None,
        must_not_violations=sum(r.get("must_not_violations") or 0 for r in scored) if compact_mode else None,
        unknown_refs=sum(r.get("unknown_refs") or 0 for r in scored) if compact_mode else None,
        skill_duplicates=sum(r.get("skill_duplicates") or 0 for r in scored),
        instructions_followed_rate=_rate(r.get("instructions_followed") for r in scored),
        avg_compactions=_rate(r.get("compaction_count") for r in scored) if compact_mode else None,
        avg_summary_tokens=_rate(c["tokens"]["output"] for c in compactions),
        avg_compact_seconds=_rate(c["seconds"] for c in compactions),
        cached_share=sum(c["tokens"]["cached_input"] for c in compactions) / tokens_in if tokens_in else None,
        fallback_rate=_rate(c["method"] == "text" for c in compactions),
        fallback_reasons=dict(Counter(c["reason"] for c in compactions if c["reason"])),
        truncated=sum(bool(c.get("truncated")) for c in compactions) if compact_mode else None,
        manual_errors=sum(1 for r in rows if r.get("manual_error")),
    )


def summarize(batch: evaluation.AnswerBatch) -> dict[str, Any]:
    rows = [batch.rows[q.id] for q in batch.questions if q.id in batch.rows]
    by_kind: dict[int, list[Mapping[str, Any]]] = {}
    for row in rows:
        by_kind.setdefault(int(row.get("kind", 0)), []).append(row)
    scenarios = [
        dict(
            id=row["id"],
            kind=row.get("kind"),
            compactions=row.get("compaction_count"),
            methods=row.get("methods"),
            correct=evaluation.question_correct(row["score"]),
            must_keep_rate=row.get("must_keep_rate"),
            must_not_violations=row.get("must_not_violations"),
            error=row.get("error") or row.get("manual_error"),
        )
        for row in rows
    ]
    return dict(
        settings=dict(batch.settings),
        **metrics(rows),
        by_kind={str(kind): metrics(group) for kind, group in sorted(by_kind.items())},
        scenarios=scenarios,
    )


def finish(batch: evaluation.AnswerBatch) -> dict[str, Any]:
    return summarize(batch)


def aggregate(results: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """반복 실행: 숫자 지표는 평균·최소·최대, 횟수 묶음은 합친다."""

    def combine(values: Sequence[Any]) -> Any:
        present = [v for v in values if v is not None]
        if not present:
            return None  # 모든 회에서 해당 없음(예: 그 종류가 모두 실패)
        numbers = [v for v in present if isinstance(v, (int, float)) and not isinstance(v, bool)]
        if len(numbers) == len(present):
            return dict(mean=mean(numbers), min=min(numbers), max=max(numbers))
        if all(isinstance(v, dict) for v in values if v is not None):
            total: Counter[str] = Counter()
            for value in values:
                total.update(value or {})
            return dict(total)
        return None

    def merge(groups: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        keys = [k for k in groups[0] if k not in {"settings", "by_kind", "scenarios"}]
        return {k: combine([g.get(k) for g in groups]) for k in keys}

    kinds = sorted({k for r in results for k in r.get("by_kind", {})})
    return dict(
        runs=len(results),
        settings=dict(results[0].get("settings", {})) if results else {},
        **merge(results),
        by_kind={k: merge([r["by_kind"][k] for r in results if k in r.get("by_kind", {})]) for k in kinds},
    )


def rejudge(report: Path, judge: Any, scenarios: Sequence[Scenario]) -> tuple[Path, dict[str, Any]]:
    """답을 다시 받지 않고 탐침만 다시 채점한다. 결과 `보고서.rejudged-<방식>.jsonl`."""
    out, _ = evaluation.rejudge_report(report, judge, [s.question for s in scenarios])
    rows = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines() if line.strip()]
    known = {s.id: s.question for s in scenarios}
    questions = [known.get(r["id"]) or evaluation.Question(r["id"], r["type"], ()) for r in rows]
    batch = evaluation.AnswerBatch(questions, {r["id"]: r for r in rows}, "", {}, out)
    return out, summarize(batch)
