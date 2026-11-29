"""메인 답변 없이 읽기·탐색이 보고한 근거만 평가한다."""

import json
import sqlite3
from collections import defaultdict
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from functools import partial
from hashlib import sha256
from pathlib import Path
from time import monotonic
from typing import Any, Literal

from mailmgr.core.store import now_utc
from mailmgr.features.qa import evaluation, explore
from mailmgr.features.qa.domain.ledger import Ledger
from mailmgr.features.qa.domain.limits import Budget
from mailmgr.features.qa.evaluation_text import judge_json
from mailmgr.features.qa.graph import ObservedLlm
from mailmgr.features.qa.ports import Deps, EvidenceResult
from mailmgr.features.qa.runner import error_code, tokens_of
from mailmgr.features.qa.summary_scoring import SUMMARY_TYPES
from mailmgr.features.qa.tools import evidence_lines

Mode = Literal["bare", "hint"]
BenchTask = Callable[[Deps, Budget, Callable[[], None]], dict[str, Any]]


@dataclass(frozen=True)
class BenchJudgement:
    verdict: str
    reason: str


BenchJudge = Callable[[str, bool], evaluation.JudgeValue[BenchJudgement]]

EXPLORE_STEPS_RANGE = range(1, 51)


@contextmanager
def explore_steps(steps: int | None) -> Iterator[None]:
    """측정 동안만 읽기·탐색 호출 상한을 바꾼다(판 사이 상한을 맞춰 도구 차이만 보려고)."""
    if steps is None:
        yield
        return
    if steps not in EXPLORE_STEPS_RANGE:
        raise ValueError("읽기·탐색 호출 상한은 1~50이어야 합니다")
    previous = explore.EXPLORE_STEPS
    explore.EXPLORE_STEPS = steps
    try:
        yield
    finally:
        explore.EXPLORE_STEPS = previous


@dataclass(frozen=True)
class BenchJudges:
    primary: BenchJudge
    backup: BenchJudge | None = None
    mode: evaluation.JudgeMode = "local"
    lane_count: int = 0


def parse_judgement(text: str, has_answer: bool) -> BenchJudgement:
    value = judge_json(text)
    allowed = ("sufficient", "partial", "none") if has_answer else ("clean", "misleading")
    if not isinstance(value, dict):
        raise ValueError("invalid_bench_judgement")
    verdict, reason = value.get("verdict"), value.get("reason")
    if (
        not isinstance(verdict, str)
        or verdict not in allowed
        or not isinstance(reason, str)
        or not 1 <= len(reason.strip()) <= 100
    ):
        raise ValueError("invalid_bench_judgement")
    return BenchJudgement(verdict, reason.strip())


def load_questions(
    conn: sqlite3.Connection, qa_files: Sequence[Path], select: Path | None, *, label: str = "읽기·탐색"
) -> list[evaluation.Question]:
    questions = evaluation.load_questions(conn, qa_files)
    chosen: set[str] | None = None
    if select is not None:
        try:
            lines = select.read_text(encoding="utf-8-sig").splitlines()
        except (OSError, ValueError):
            raise ValueError("문항 선택 목록을 읽을 수 없습니다") from None
        chosen = {line for raw in lines if (line := raw.strip()) and not line.startswith("#")}
        if chosen.difference(q.id for q in questions):
            raise ValueError("문항 선택 목록에 문항 파일에 없는 번호가 있습니다")
    selected = [
        q
        for q in questions
        if q.type not in SUMMARY_TYPES and q.summary is None and (chosen is None or q.id in chosen)
    ]
    if not selected:
        raise ValueError(f"{label} 벤치마크 문항이 비었습니다")
    return selected


def _explore_with_starts(
    task: str,
    mail_ids: Sequence[int],
    *,
    deps: Deps,
    ledger: Ledger,
    budget: Budget,
    check_cancel: Callable[[], None],
) -> EvidenceResult:
    """시작 메일 목록을 이 판의 읽기·탐색 인터페이스로 넘긴다(이 판은 여러 통을 그대로 받는다)."""
    return explore.explore(
        task,
        deps=deps,
        ledger=ledger,
        budget=budget,
        check_cancel=check_cancel,
        mail_ids=list(mail_ids),
        history=True,
    )


def _judge_fields(turn: evaluation.QuestionTurn) -> dict[str, Any]:
    return dict(question=turn.question, answer=turn.answer, must_contain=turn.must_contain or ())


def _question_hash(turn: evaluation.QuestionTurn) -> str:
    payload = json.dumps(_judge_fields(turn), ensure_ascii=False, sort_keys=True)
    return sha256(payload.encode("utf-8")).hexdigest()


def _empty_row(turn: evaluation.QuestionTurn) -> dict[str, Any]:
    return dict(
        answer_mail_ids=list(turn.answer_mail_ids),
        start_mail_ids=[],
        explore_steps=explore.EXPLORE_STEPS,
        reported_evidence=[],
        reported_mail_ids=[],
        overlap_count=0,
        overlap=False,
        verdict=None,
        reason="",
        judge_by=None,
        trace={},
        history=[],
        fold_count=0,
        note="",
        llm_calls=0,
        tokens=dict(input=0, cached_input=0, output=0),
        failed=False,
    )


def explore_question(
    turn: evaluation.QuestionTurn,
    mode: Mode,
    deps: Deps,
    budget: Budget,
    check_cancel: Callable[[], None],
) -> dict[str, Any]:
    row = _empty_row(turn)
    ledger = Ledger()
    observed = ObservedLlm(deps.llm, lambda _: None)
    baseline = observed.usage()
    try:
        if mode == "hint":
            # 메인 semantic_search와 같은 포트가 대상 메일과 하이브리드 검색을 처리한다.
            result = deps.search.search(
                turn.question,
                in_attachments=True,
                ready_wait=min(15.0, budget.time_left()),
                check_cancel=check_cancel,
            )
            row["start_mail_ids"] = list(dict.fromkeys(c.row.mail_id for c in result.candidates))[:3]
        check_cancel()
        evidence = _explore_with_starts(
            turn.question,
            row["start_mail_ids"],
            deps=replace(deps, llm=observed),
            ledger=ledger,
            budget=budget,
            check_cancel=check_cancel,
        )
        trace = dict(evidence.trace or {})
        row["history"] = evidence.history or []
        row.update(trace=trace, note=evidence.note, fold_count=_fold_count(row["history"]))
        record_evidence(
            row, turn, ledger, evidence, failed=trace.get("end") in ("failed", "time", "too_long")
        )
    except Exception as exc:
        row.update(verdict="failed", failed=True, error=error_code(exc))
    return dict(row, llm_calls=observed.calls, tokens=(observed.usage() - baseline).as_dict())


def record_evidence(
    row: dict[str, Any],
    turn: evaluation.QuestionTurn,
    ledger: Ledger,
    evidence: EvidenceResult,
    *,
    failed: bool,
) -> None:
    row["reported_evidence"] = list(evidence.evidence)
    entries = [ledger.get(n) for n in evidence.evidence]
    mail_ids = list(
        dict.fromkeys(mid for e in entries for mid in (e.mail_id, *e.mail_ids) if mid is not None)
    )
    overlap = len(set(turn.answer_mail_ids).intersection(mail_ids))
    row.update(
        reported_mail_ids=mail_ids,
        overlap_count=overlap,
        overlap=bool(overlap),
    )
    if failed:
        row.update(verdict="failed", failed=True)
    elif evidence.evidence:
        row["judge_input"] = json.dumps(
            dict(
                **_judge_fields(turn),
                has_answer_evidence=bool(turn.answer_mail_ids),
                evidence="\n".join(evidence_lines(ledger, evidence.evidence)),
            ),
            ensure_ascii=False,
        )
    else:
        row["verdict"] = "none" if turn.answer_mail_ids else "clean"


def answer_all(
    questions: Sequence[evaluation.Question],
    run_with_deps: Callable[[BenchTask], dict[str, Any]],
    *,
    mode: Mode,
    repeat: int,
    report: Path,
    resume: bool = False,
    lanes: evaluation.AnswerLanes | None = None,
    cancel_running: Callable[[], None] = lambda: None,
) -> evaluation.AnswerBatch:
    settings = dict(mode=mode, repeat=repeat)
    return collect_benchmark_answers(
        questions,
        run_with_deps,
        lambda q, deps, budget, check: explore_question(q.turns[0], mode, deps, budget, check),
        lambda q: _empty_row(q.turns[0]),
        lambda q: settings,
        settings=settings,
        report=report,
        resume=resume,
        lanes=lanes,
        cancel_running=cancel_running,
    )


def _upgrade_report_row(row: dict[str, Any]) -> None:
    if "reader_steps" in row:
        row.setdefault("explore_steps", row.pop("reader_steps"))
    if row.get("benchmark") == "evidence":
        row["benchmark"] = "semantic_search"


def collect_benchmark_answers(
    questions: Sequence[evaluation.Question],
    run_with_deps: Callable[[BenchTask], dict[str, Any]],
    explore_question: Callable[[evaluation.Question, Deps, Budget, Callable[[], None]], dict[str, Any]],
    empty_row: Callable[[evaluation.Question], dict[str, Any]],
    identity_fields: Callable[[evaluation.Question], dict[str, Any]],
    *,
    settings: dict[str, Any],
    report: Path,
    resume: bool,
    lanes: evaluation.AnswerLanes | None,
    cancel_running: Callable[[], None],
) -> evaluation.AnswerBatch:
    def identity(q: evaluation.Question) -> dict[str, Any]:
        return dict(id=q.id, type=q.type, **identity_fields(q), question_hash=_question_hash(q.turns[0]))

    def restore(q: evaluation.Question, row: dict[str, Any]) -> bool:
        _upgrade_report_row(row)
        if any(row.get(k) != v for k, v in identity(q).items()) or row.get("answer_mail_ids") != list(
            q.turns[0].answer_mail_ids
        ):
            raise ValueError("평가 보고서의 문항 또는 방식이 현재 실행과 다릅니다")
        if row["verdict"] is None and not isinstance(row.get("judge_input"), str):
            raise ValueError("평가 보고서의 채점 대기 줄 형식을 확인하세요")
        return False

    def answer(q: evaluation.Question, stopped: Callable[[], bool]) -> dict[str, Any]:
        def read(deps: Deps, budget: Budget, check_cancel: Callable[[], None]) -> dict[str, Any]:
            def check() -> None:
                if stopped():
                    raise InterruptedError("stopped")
                check_cancel()

            return explore_question(q, deps, budget, check)

        started = monotonic()
        try:
            row = run_with_deps(read)
        except Exception as exc:
            row = empty_row(q)
            row.update(verdict="failed", failed=True, error=error_code(exc), tokens=tokens_of(exc).as_dict())
        return dict(identity(q) | row, seconds=monotonic() - started)

    return evaluation.collect_answers(
        list(questions),
        answer,
        restore,
        settings=settings,
        report=report,
        resume=resume,
        lanes=lanes,
        cancel_running=cancel_running,
    )


def judge_pending_rows(
    batch: evaluation.AnswerBatch,
    judges: BenchJudges,
    stopped: Callable[[], bool] = lambda: False,
    *,
    after_score: Callable[[dict[str, Any]], None] | None = None,
) -> None:
    fallback = evaluation.JudgeFallback(stopped)
    backup = judges.backup
    batch.settings["judge"] = judges.mode

    def score(_q: evaluation.Question, original: dict[str, Any]) -> dict[str, Any]:
        row = dict(original)
        row.pop("judge_endpoint", None)
        args = row["judge_input"], bool(row["answer_mail_ids"])
        try:
            result, attribution = fallback.run(
                partial(judges.primary, *args),
                partial(backup, *args) if backup is not None else None,
                judges.mode,
            )
        except Exception:
            row["verdict"] = "judge_failed"
        else:
            row.update(verdict=result.verdict, reason=result.reason)
            attribution.record(row)
        if after_score is not None:
            after_score(row)
        return row

    evaluation.judge_rows(
        batch,
        lambda row: row["verdict"] is None and "judge_input" in row,
        score,
        stopped,
        evaluation.judge_concurrency(judges.mode, judges.lane_count),
    )


def rejudge_report(
    report: Path,
    judges: BenchJudges,
    *,
    metrics: Callable[[Sequence[dict[str, Any]]], dict[str, Any]] | None = None,
    after_score: Callable[[dict[str, Any]], None] | None = None,
    validate: Callable[[dict[str, Any]], None] | None = None,
) -> tuple[Path, dict[str, Any]]:
    """보고서에 남긴 입력을 다시 채점하고 새 보고서와 지표를 돌려준다."""
    rows: dict[str, dict[str, Any]] = {}
    questions = []
    for line in report.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        _upgrade_report_row(row)
        if validate is not None:
            validate(row)
        qid = row["id"]
        if qid in rows:
            raise ValueError("평가 보고서의 문항 번호가 중복됩니다")
        if "judge_input" in row:
            if not isinstance(row["judge_input"], str):
                raise ValueError("평가 보고서의 채점 입력 형식을 확인하세요")
            row.update(verdict=None, reason="", judge_by=None)
            row.pop("judge_endpoint", None)
        rows[qid] = row
        questions.append(evaluation.Question(qid, row["type"], ()))

    out = evaluation.rejudge_path(report, judges.mode)
    batch = evaluation.AnswerBatch(questions, rows, now_utc(), {}, out)
    evaluation.rewrite_report(batch)
    judge_pending_rows(batch, judges, after_score=after_score)
    return out, summarize(batch, metrics or _metrics)


def _rejected_quotes(row: Mapping[str, Any]) -> int:
    if "rejected_quotes" in row["trace"]:
        return int(row["trace"]["rejected_quotes"])
    # 첫 T3c 기준선은 이력에만 인용 거부를 기록했다.
    return sum(bool(item["reason"]) for event in row.get("history", ()) for item in event.get("report", ()))


def _fold_count(history: Sequence[Mapping[str, Any]]) -> int:
    return sum("fold" in event for event in history)


def _report_registered_quotes(row: Mapping[str, Any]) -> int:
    if "report_registered_quotes" in row["trace"]:
        return int(row["trace"]["report_registered_quotes"])
    return sum(
        item["registered"] is not None and not item.get("duplicate")
        for event in row.get("history", ())
        for item in event.get("report", ())
    )


def quality_rates(rows: Sequence[dict[str, Any]]) -> dict[str, Any]:
    known = [r for r in rows if r["verdict"] in ("sufficient", "partial", "none")]
    unknown = [r for r in rows if r["verdict"] in ("clean", "misleading")]
    sufficient = sum(r["verdict"] == "sufficient" for r in known)
    return dict(
        questions=len(rows),
        known_scored=len(known),
        unknown_scored=len(unknown),
        sufficient_rate=sufficient / len(known) if known else None,
        sufficient_or_partial_rate=sum(r["verdict"] != "none" for r in known) / len(known) if known else None,
        overlap_rate=sum(r["overlap"] for r in known) / len(known) if known else None,
        clean_rate=sum(r["verdict"] == "clean" for r in unknown) / len(unknown) if unknown else None,
    )


def _metrics(rows: Sequence[dict[str, Any]]) -> dict[str, Any]:
    tools = [t for row in rows for t in row["trace"].get("tools", ())]
    input_tokens = sum(r["tokens"]["input"] for r in rows)
    cached_input = sum(r["tokens"].get("cached_input", 0) for r in rows)
    return dict(
        **quality_rates(rows),
        avg_calls=sum(r["llm_calls"] for r in rows) / len(rows) if rows else 0.0,
        avg_input_tokens=input_tokens / len(rows) if rows else 0.0,
        cache_hit_rate=cached_input / input_tokens if input_tokens else None,
        avg_seconds=sum(r["seconds"] for r in rows) / len(rows) if rows else 0.0,
        tool_errors=sum(bool(t.get("error")) for t in tools),
        zero_hits=sum(t.get("hits") == 0 for t in tools),
        sh_calls=sum(t.get("tool") == "sh" for t in tools),
        ask_image_calls=sum(t.get("tool") == "ask_image" for t in tools),
        image_questions=sum(t.get("image_questions", 0) for t in tools),
        find_attachment_calls=sum(t.get("tool") == "find_attachment" for t in tools),
        interim_reports=sum(r["trace"].get("interim_reports", 0) for r in rows),
        interim_registered_quotes=sum(r["trace"].get("interim_registered_quotes", 0) for r in rows),
        rebuild_count=sum(r["trace"].get("rebuild_count", 0) for r in rows),
        report_registered_quotes=sum(_report_registered_quotes(r) for r in rows),
        fold_count=sum(
            r["fold_count"] if "fold_count" in r else _fold_count(r.get("history", ())) for r in rows
        ),
        capped=sum(bool(r["trace"].get("capped")) for r in rows),
        rejected_quotes=sum(_rejected_quotes(r) for r in rows),
        report_retries=sum(r["trace"].get("report_retries", 0) for r in rows),
        failed=sum(r["failed"] for r in rows),
        judge_failed=sum(r["verdict"] == "judge_failed" for r in rows),
        avg_note_chars=sum(len(r["note"]) for r in rows) / len(rows) if rows else 0.0,
    )


def finish(batch: evaluation.AnswerBatch) -> dict[str, Any]:
    return summarize(batch, _metrics)


def summarize(
    batch: evaluation.AnswerBatch,
    metrics: Callable[[Sequence[dict[str, Any]]], dict[str, Any]],
) -> dict[str, Any]:
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    rows = [batch.rows[q.id] for q in batch.questions if q.id in batch.rows]
    for row in rows:
        grouped[row["type"]].append(row)
    return dict(**metrics(rows), by_type={kind: metrics(group) for kind, group in grouped.items()})


def aggregate(results: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    def metrics(runs: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        result = {}
        for key in runs[0]:
            if key == "by_type":
                continue
            values = [run[key] for run in runs if run[key] is not None]
            result[key] = (
                dict(mean=sum(values) / len(values), min=min(values), max=max(values)) if values else None
            )
        return result

    groups: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for run in results:
        for kind, group in run["by_type"].items():
            groups[kind].append(group)
    return dict(
        runs=len(results), **metrics(results), by_type={kind: metrics(runs) for kind, runs in groups.items()}
    )
