"""메인 에이전트 없이 검색·관련도 채점·인용 등록을 단계별로 잰다."""

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, TypedDict

from mailmgr.features.qa import evaluation, explore_bench
from mailmgr.features.qa.domain.ledger import Ledger
from mailmgr.features.qa.domain.limits import Budget
from mailmgr.features.qa.evaluation_text import normalize
from mailmgr.features.qa.graph import ObservedLlm
from mailmgr.features.qa.ports import Deps
from mailmgr.features.qa.runner import error_code
from mailmgr.features.qa.semantic_search import semantic_search

FAILURE_STAGES = (
    "grade_invalid",
    "search_miss",
    "answer_not_sent",
    "grader_dropped",
    "quote_rejected",
    "insufficient",
)


class SearchConditions(TypedDict):
    query: str
    variants: list[str]
    date_from: str | None
    date_to: str | None
    people: list[str]
    in_attachments: bool


@dataclass(frozen=True)
class ReplayedConditions:
    source: str
    conditions: SearchConditions


def _conditions(query: str, recorded: Mapping[str, Any]) -> SearchConditions:
    return SearchConditions(
        query=query,
        variants=recorded.get("variants", []),
        date_from=recorded.get("date_from"),
        date_to=recorded.get("date_to"),
        people=recorded.get("people", []),
        in_attachments=recorded.get("in_attachments", True),
    )


def _first_search(row: Mapping[str, Any]) -> SearchConditions | None:
    turns = row.get("turns") or ()
    if not turns:
        return None
    process = turns[0].get("process") or {}
    step = next((s for s in process.get("steps") or () if s.get("tool") == "semantic_search"), None)
    if step is None:
        return None
    arguments = step.get("conditions") or {}
    query = arguments.get("query")
    if not isinstance(query, str):
        return None
    # 일반 도구는 tool을 붙이고, semantic_search의 각 검색 회차는 query만 붙여 장부에 기록한다.
    # 다른 도구와 재검색이 섞여 있어도 첫 semantic_search에 대응하는 첫 검색 조건을 고른다.
    applied: Mapping[str, Any] = next(
        (
            s
            for s in process.get("searched") or ()
            if s.get("tool", "semantic_search") == "semantic_search" and isinstance(s.get("query"), str)
        ),
        {},
    )
    return _conditions(
        query,
        arguments
        | {
            key: applied[key]
            for key in ("date_from", "date_to", "people", "in_attachments")
            if key in applied
        },
    )


def load_conditions(reports: Sequence[Path]) -> dict[str, ReplayedConditions]:
    by_id: dict[str, ReplayedConditions] = {}
    for report in reports:
        try:
            with report.open(encoding="utf-8-sig") as lines:
                for line in lines:
                    if not line.strip():
                        continue
                    row = json.loads(line)
                    qid = row["id"]
                    if qid not in by_id and (conditions := _first_search(row)) is not None:
                        by_id[qid] = ReplayedConditions(str(report), conditions)
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            raise ValueError("검색 조건 보고서를 읽을 수 없습니다") from None
    return by_id


def _search_for(turn: evaluation.QuestionTurn, replay: ReplayedConditions | None) -> ReplayedConditions:
    return replay if replay is not None else ReplayedConditions("default", _conditions(turn.question, {}))


def _stage_counts(
    history: Sequence[Mapping[str, Any]], gold: set[int], must_contain: Sequence[str] = ()
) -> dict[str, Any]:
    gold_ranks: set[int] = set()
    retained: set[int] = set()
    first_round_hit = False
    first_gold_rank = None
    rounds = gold_candidates = gold_relevant = rejected_quotes = gold_rejected = 0
    gold_sent_candidates = gold_sent_chunks = report_retries = retry_registered_quotes = 0
    found_terms: set[str] = set()
    terms = {term for text in must_contain if (term := normalize(text))}
    graded = False
    registered: set[int] = set()
    strategies: list[str] = []
    for event in history:
        if "search" in event:
            rounds += 1
            gold_ranks = {c["rank"] for c in event["candidates"] if c["mail_id"] in gold}
            retained.clear()
            gold_candidates += len(gold_ranks)
            for candidate in event["candidates"]:
                if candidate["rank"] not in gold_ranks:
                    continue
                chunks = candidate.get("chunks", [candidate])
                sent = [chunk["text"] for chunk in chunks if chunk.get("sent_chars")]
                gold_sent_candidates += bool(sent)
                gold_sent_chunks += len(sent)
                headings = [chunk["header"] for chunk in chunks if isinstance(chunk.get("header"), str)]
                header = candidate.get("header_source", {})
                if header.get("sent_chars"):
                    headings.append(header["text"])
                for text in (*sent, *headings):
                    normalized = normalize(text)
                    found_terms.update(term for term in terms - found_terms if term in normalized)
            if gold_ranks and first_gold_rank is None:
                first_gold_rank = min(gold_ranks)
                first_round_hit = rounds == 1
        if "grade" in event:
            graded = True
        if event.get("report_retry"):
            report_retries += 1
        if "register" in event:
            item = event["register"]
            rank = item["n"]
            quoted = item.get("relevant", item.get("source") is not None)
            if rank in gold_ranks and quoted and rank not in retained:
                retained.add(rank)
                gold_relevant += 1
            if item["reason"] in (
                "quote_mismatch",
                "quote_limit",
                "unknown_source",
                "empty_source",
                "mail_unavailable",
            ):
                rejected_quotes += 1
                gold_rejected += rank in gold_ranks
            if item["registered"] is not None:
                if rank in gold_ranks:
                    registered.add(item["registered"])
                retry_registered_quotes += bool(event.get("retry") and not item.get("duplicate"))
        if "strategy" in event:
            strategies.append(event["strategy"])
    return dict(
        search_rounds=rounds,
        first_round_hit=first_round_hit,
        any_round_hit=first_gold_rank is not None,
        first_gold_rank=first_gold_rank,
        gold_candidates=gold_candidates,
        gold_sent_candidates=gold_sent_candidates,
        gold_sent_chunks=gold_sent_chunks,
        gold_answer_sent=terms <= found_terms if terms and graded and gold_candidates else None,
        gold_relevant=gold_relevant,
        gold_registered=len(registered),
        rejected_quotes=rejected_quotes,
        gold_rejected_quotes=gold_rejected,
        report_retries=report_retries,
        retry_registered_quotes=retry_registered_quotes,
        strategies=strategies,
        would_explore="explore" in strategies,
    )


def _classify(row: dict[str, Any]) -> None:
    stage = None
    if row["verdict"] in ("partial", "none"):
        if any(
            e.get("grade") is not None and e.get("error") in ("invalid_grade", "output_limit")
            for e in row["history"]
        ):
            # 채점 모델이 잘린·깨진 JSON을 내거나 출력 한도를 넘겨 근거가 0개가 된 것.
            # 다시 돌려도 같은 결과라 실행 실패로 세지 않는다.
            stage = "grade_invalid"
        elif not row["any_round_hit"]:
            stage = "search_miss"
        elif row.get("gold_answer_sent") is False:
            stage = "answer_not_sent"
        elif not row["gold_relevant"]:
            stage = "grader_dropped"
        elif not row["gold_registered"] and row["gold_rejected_quotes"]:
            stage = "quote_rejected"
        else:
            stage = "insufficient"
    row["failure_stage"] = stage


def _empty_row(turn: evaluation.QuestionTurn) -> dict[str, Any]:
    return dict(
        answer_mail_ids=list(turn.answer_mail_ids),
        reported_evidence=[],
        reported_mail_ids=[],
        overlap_count=0,
        overlap=False,
        verdict=None,
        reason="",
        judge_by=None,
        history=[],
        trace={},
        note="",
        llm_calls=0,
        tokens=dict(input=0, cached_input=0, output=0),
        failed=False,
        failure_stage=None,
        **_stage_counts([], set()),
    )


def find_question(
    turn: evaluation.QuestionTurn,
    deps: Deps,
    budget: Budget,
    check_cancel: Callable[[], None],
    *,
    replay: ReplayedConditions | None = None,
    with_explore: bool = False,
) -> dict[str, Any]:
    search = _search_for(turn, replay)
    row = dict(**_empty_row(turn), conditions_source=search.source, conditions=search.conditions)
    ledger = Ledger()
    observed = ObservedLlm(deps.llm, lambda _: None)
    baseline = observed.usage()
    try:
        evidence = semantic_search(
            **search.conditions,
            deps=replace(deps, llm=observed),
            ledger=ledger,
            budget=budget,
            check_cancel=check_cancel,
            history=True,
            explore_fallback=with_explore,
        )
        history = evidence.history or []
        trace = dict(evidence.trace or {})
        end = history[-1].get("end") if history else None
        row.update(history=history, trace=trace, note=evidence.note)
        explore_bench.record_evidence(
            row,
            turn,
            ledger,
            evidence,
            failed=end in ("time", "too_long", "grader_failed")
            or trace.get("end") in ("failed", "time", "too_long"),
        )
    except Exception as exc:
        row.update(
            verdict="failed",
            failed=True,
            error=error_code(exc),
            history=getattr(exc, "semantic_search_history", []),
        )
    row.update(_stage_counts(row["history"], set(turn.answer_mail_ids), turn.must_contain or ()))
    _classify(row)
    return dict(row, llm_calls=observed.calls, tokens=(observed.usage() - baseline).as_dict())


def answer_all(
    questions: Sequence[evaluation.Question],
    run_with_deps: Callable[[explore_bench.BenchTask], dict[str, Any]],
    *,
    repeat: int,
    report: Path,
    replayed: Mapping[str, ReplayedConditions] | None = None,
    with_explore: bool = False,
    resume: bool = False,
    lanes: evaluation.AnswerLanes | None = None,
    cancel_running: Callable[[], None] = lambda: None,
) -> evaluation.AnswerBatch:
    settings = dict(benchmark="semantic_search", with_explore=with_explore, repeat=repeat)
    replay_by_id = replayed if replayed is not None else {}

    def identity(q: evaluation.Question) -> dict[str, Any]:
        search = _search_for(q.turns[0], replay_by_id.get(q.id))
        return dict(**settings, conditions_source=search.source, conditions=search.conditions)

    return explore_bench.collect_benchmark_answers(
        questions,
        run_with_deps,
        lambda q, deps, budget, check: find_question(
            q.turns[0], deps, budget, check, replay=replay_by_id.get(q.id), with_explore=with_explore
        ),
        lambda q: _empty_row(q.turns[0]),
        identity,
        settings=settings,
        report=report,
        resume=resume,
        lanes=lanes,
        cancel_running=cancel_running,
    )


def judge_pending_rows(batch: evaluation.AnswerBatch, judges: explore_bench.BenchJudges) -> None:
    explore_bench.judge_pending_rows(batch, judges, after_score=_classify)


def rejudge_report(report: Path, judges: explore_bench.BenchJudges) -> tuple[Path, dict[str, Any]]:
    def validate(row: dict[str, Any]) -> None:
        if row.get("benchmark") != "semantic_search":
            raise ValueError("근거 찾기 벤치마크 보고서가 필요합니다")

    return explore_bench.rejudge_report(
        report, judges, metrics=_metrics, after_score=_classify, validate=validate
    )


def _metrics(rows: Sequence[dict[str, Any]]) -> dict[str, Any]:
    known = [r for r in rows if r["answer_mail_ids"] and r["search_rounds"]]
    completed = [r for r in known if not r["failed"]]
    gold_candidates = sum(r["gold_candidates"] for r in known)
    gold_ranks = [r["first_gold_rank"] for r in known if r["first_gold_rank"] is not None]
    searched = [r for r in rows if r["search_rounds"]]
    answer_sent = [r["gold_answer_sent"] for r in known if r.get("gold_answer_sent") is not None]
    quality = explore_bench.quality_rates(rows)
    quality["overlap_rate"] = sum(r["overlap"] for r in completed) / len(completed) if completed else None
    return dict(
        **quality,
        first_round_hit_rate=sum(r["first_round_hit"] for r in known) / len(known) if known else None,
        any_round_hit_rate=sum(r["any_round_hit"] for r in known) / len(known) if known else None,
        avg_first_gold_rank=sum(gold_ranks) / len(gold_ranks) if gold_ranks else None,
        gold_candidates=gold_candidates,
        gold_sent_candidates=sum(r.get("gold_sent_candidates", 0) for r in known),
        gold_sent_chunks=sum(r.get("gold_sent_chunks", 0) for r in known),
        gold_answer_sent_rate=sum(answer_sent) / len(answer_sent) if answer_sent else None,
        gold_relevant=sum(r["gold_relevant"] for r in known),
        gold_kept_rate=sum(r["gold_relevant"] for r in known) / gold_candidates if gold_candidates else None,
        gold_registered=sum(r["gold_registered"] for r in known),
        rejected_quotes=sum(r["rejected_quotes"] for r in rows),
        gold_rejected_quotes=sum(r["gold_rejected_quotes"] for r in known),
        report_retries=sum(r.get("report_retries", 0) for r in rows),
        retry_registered_quotes=sum(r.get("retry_registered_quotes", 0) for r in rows),
        retry_rate=sum(r["search_rounds"] > 1 for r in searched) / len(searched) if searched else None,
        rewrites=sum(r["strategies"].count("rewrite") for r in rows),
        relaxations=sum(r["strategies"].count("relax") for r in rows),
        would_explore_rate=sum(r["would_explore"] for r in searched) / len(searched) if searched else None,
        sh_calls=sum(
            action.get("tool") == "sh"
            for row in rows
            for event in row.get("history", ())
            for action in event.get("explore", ())
        ),
        avg_calls=sum(r["llm_calls"] for r in rows) / len(rows) if rows else 0.0,
        avg_input_tokens=sum(r["tokens"]["input"] for r in rows) / len(rows) if rows else 0.0,
        avg_seconds=sum(r["seconds"] for r in rows) / len(rows) if rows else 0.0,
        failed=sum(r["failed"] for r in rows),
        judge_failed=sum(r["verdict"] == "judge_failed" for r in rows),
        **{stage: sum(r["failure_stage"] == stage for r in rows) for stage in FAILURE_STAGES},
    )


def finish(batch: evaluation.AnswerBatch) -> dict[str, Any]:
    return explore_bench.summarize(batch, _metrics)
