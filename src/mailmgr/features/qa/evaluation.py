"""답변 평가. 내용은 명시적 보고서에만 쓰고 집계·진행·저장은 숫자로 제한한다."""

import json
import random
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import nullcontext
from dataclasses import asdict, dataclass
from functools import partial
from pathlib import Path
from statistics import median
from tempfile import NamedTemporaryFile
from threading import Event, Lock
from time import monotonic, sleep
from typing import Any, Literal

from mailmgr.core.llm.config import swapped_endpoints
from mailmgr.core.store import now_utc
from mailmgr.features.qa.domain.answer import Citation, parse_draft
from mailmgr.features.qa.domain.context import Turn
from mailmgr.features.qa.evaluation_text import judge_json, normalize, strip_citations
from mailmgr.features.qa.events import upgrade_explore_trace
from mailmgr.features.qa.graph import RunResult
from mailmgr.features.qa.ports import TokenUsage
from mailmgr.features.qa.runner import error_code, tokens_of
from mailmgr.features.qa.summary_scoring import (
    SUMMARY_TYPES,
    SummaryJudgement,
    SummaryRequest,
    SummarySpec,
    SummaryUnit,
    content_lines,
    keyword_lines,
    load_summary_spec,
    split_units,
    summary_metrics,
)


@dataclass(frozen=True)
class LaneJudgement[T]:
    verdict: T
    endpoint: str


type JudgeValue[T] = T | LaneJudgement[T] | None

Judge = Callable[[str, Sequence[str], str], JudgeValue[bool]]
"""질문·정답 핵심 문자열·출처 링크를 뺀 답변을 받아 같은 뜻을 모두 담았는지 판정한다. 실패는 예외로 알린다."""

SummaryJudge = Callable[[SummaryRequest], JudgeValue[SummaryJudgement]]
JudgeMode = Literal["local", "external"]
JudgeBy = Literal["local", "external", "backup"]


@dataclass(frozen=True)
class JudgeAttribution:
    by: JudgeBy
    endpoint: str | None = None

    def record(self, fields: dict[str, Any]) -> None:
        fields["judge_by"] = self.by
        if self.endpoint is not None:
            fields["judge_endpoint"] = self.endpoint


def _attributed[T](value: T | LaneJudgement[T], by: JudgeBy) -> tuple[T, JudgeAttribution]:
    if isinstance(value, LaneJudgement):
        return value.verdict, JudgeAttribution(by, value.endpoint)
    return value, JudgeAttribution(by)


NO_EVIDENCE_TYPES = frozenset({"unresolved", "unanswerable", "near_miss_unknown"})
"""근거 메일 없이 실릴 수 있는 문항 유형. 근거가 없으면 "모름"이 정답으로 채점된다(v1.1·v1.2 배포본)."""

JUDGE_CONCURRENCY = 4
"""외부 채점에서 동시에 부르는 채점 수. CLI 호출은 한 번에 6~8초가 걸린다. 평소(로컬) 채점은 차례로 한다."""

JUDGE_SWITCH_AFTER = 2
"""외부 기본 채점이 잇달아 이만큼 실패하면 남은 문항은 처음부터 대체 채점으로 부른다."""

# 더 넘길 곳이 없는 채점 호출의 다시 시도 간격(초). 다른 프로세스가 GPU를 잠시 쓰는 동안의 실패를 넘긴다.
JUDGE_RETRY_DELAYS = (10.0, 30.0)


def _retry_wait(seconds: float, stopped: Callable[[], bool]) -> None:
    """채점 다시 시도 전 대기. 중지 요청을 0.5초마다 확인한다."""
    deadline = monotonic() + seconds
    while not stopped() and (left := deadline - monotonic()) > 0:
        sleep(min(0.5, left))


def _with_retries[T](call: Callable[[], JudgeValue[T]], stopped: Callable[[], bool]) -> T | LaneJudgement[T]:
    for delay in (*JUDGE_RETRY_DELAYS, None):
        try:
            verdict = call()
            if verdict is None:
                raise ValueError("judge_no_verdict")
            return verdict
        except Exception:
            if delay is None or stopped():
                raise
            _retry_wait(delay, stopped)
            if stopped():
                raise
    raise AssertionError("unreachable")


@dataclass(frozen=True)
class Judges:
    """채점 방식과 그 채점. 평소(`local`)는 기본 하나를 차례로, 외부(`external`)는 기본이 실패한 문항만
    대체로 다시 부르고 `JUDGE_CONCURRENCY`개까지 동시에 부른다."""

    primary: Judge
    backup: Judge | None = None
    mode: JudgeMode = "local"
    summary_primary: SummaryJudge | None = None
    summary_backup: SummaryJudge | None = None
    summary_mode: JudgeMode | None = None
    """요약 문항 채점 방식. 없으면 `mode`를 따른다.
    요약은 평소에도 외부 채점이다(설계 "요약·정리 문항 채점")."""
    lane_count: int = 0

    @property
    def concurrency(self) -> int:
        return judge_concurrency(self.mode, self.lane_count)


def judge_concurrency(mode: JudgeMode, lane_count: int) -> int:
    return lane_count or (JUDGE_CONCURRENCY if mode == "external" else 1)


class JudgeFallback:
    """한 채점 단계 동안의 대체 규칙. 여러 스레드가 함께 부른다."""

    def __init__(self, stopped: Callable[[], bool]) -> None:
        self.stopped = stopped
        self.lock = Lock()
        self.failures = 0
        self.switched = False

    def run[T](
        self,
        primary: Callable[[], JudgeValue[T]],
        backup: Callable[[], JudgeValue[T]] | None,
        mode: JudgeMode,
    ) -> tuple[T, JudgeAttribution]:
        if mode != "external":
            backup = None
        with self.lock:
            use_primary = backup is None or not self.switched
        if use_primary:
            try:
                # 대체가 없으면(평소 로컬 채점) 다시 시도한다. 대체가 있으면 대체가 곧 다시 시도다.
                verdict = _with_retries(primary, self.stopped) if backup is None else primary()
                if verdict is None:
                    raise ValueError("judge_no_verdict")
            except Exception:
                if backup is None:
                    raise
                with self.lock:
                    self.failures += 1
                    self.switched = self.switched or self.failures >= JUDGE_SWITCH_AFTER
            else:
                with self.lock:
                    self.failures = 0
                return _attributed(verdict, mode)
        if backup is None:  # 기본만 있으면 위에서 예외를 다시 던진다
            raise RuntimeError("judge_failed")
        return _attributed(_with_retries(backup, self.stopped), "backup")


class _Fallback(JudgeFallback):
    def __init__(self, judges: Judges, stopped: Callable[[], bool] = lambda: False) -> None:
        super().__init__(stopped)
        self.judges = judges

    def fact(self, question: str, expected: Sequence[str], answer: str) -> tuple[bool, JudgeAttribution]:
        backup = self.judges.backup
        return self.run(
            partial(self.judges.primary, question, expected, answer),
            partial(backup, question, expected, answer) if backup is not None else None,
            self.judges.mode,
        )

    def summary(self, request: SummaryRequest) -> tuple[SummaryJudgement, JudgeAttribution]:
        primary, backup = self.judges.summary_primary, self.judges.summary_backup
        if primary is None:
            raise ValueError("summary_judge_unavailable")
        return self.run(
            partial(primary, request),
            partial(backup, request) if backup is not None else None,
            self.judges.summary_mode or self.judges.mode,
        )


def _judges(judge: Judge | Judges | None) -> Judges | None:
    if judge is None or isinstance(judge, Judges):
        return judge
    return Judges(judge)


@dataclass(frozen=True)
class QuestionTurn:
    question: str
    answer_mail_ids: tuple[int, ...] = ()
    must_contain: tuple[str, ...] | None = None
    answer: object = None


@dataclass(frozen=True)
class Question:
    id: str
    type: str
    turns: tuple[QuestionTurn, ...]
    summary: SummarySpec | None = None


def load_qa_file(path: Path, conn: sqlite3.Connection) -> list[Question]:
    """배포본의 합성 ID는 옆 messages.jsonl의 Message-ID를 거쳐 현재 DB 번호로 푼다."""
    current = ""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        messages_path = path.parent / "messages.jsonl"
        messages = (
            [
                json.loads(line)
                for line in messages_path.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            if messages_path.exists()
            else []
        )
        message_ids = {m["id"]: m["internet_message_id"].strip().casefold() for m in messages}
        stored = {
            (r[1] or "").strip().casefold(): int(r[0])
            for r in conn.execute("SELECT id,internet_message_id FROM mail ORDER BY is_restored DESC,id DESC")
            if r[1]
        }

        def resolve_mail(message_id: str) -> int:
            try:
                return stored[message_ids.get(message_id, message_id).strip().casefold()]
            except KeyError:
                raise _QaFileError(f"{current}: 근거 메일 {message_id}을(를) 메일함에서 찾지 못함") from None

        if not isinstance(payload, list):
            raise ValueError
        questions = []
        seen = set()
        for value in payload:
            qid, kind = value["id"], value["type"]
            current = str(qid)
            if not isinstance(qid, str) or not qid or qid in seen or not isinstance(kind, str) or not kind:
                raise ValueError
            seen.add(qid)
            raw_turns = value["turns"] if kind == "followup" else [value]
            if not isinstance(raw_turns, list) or len(raw_turns) != (2 if kind == "followup" else 1):
                raise ValueError
            summary = load_summary_spec(value, resolve_mail) if kind in SUMMARY_TYPES else None
            turns = []
            for raw in raw_turns:
                question = raw["question"]
                must = raw.get("must_contain")
                if not isinstance(question, str) or not 1 <= len(question.strip()) <= 2000:
                    raise ValueError
                if must is not None and (
                    not isinstance(must, list)
                    or not all(type(s) in (str, int, float) and str(s).strip() for s in must)
                ):
                    raise ValueError
                answers = [resolve_mail(e["message_id"]) for e in raw.get("evidence", [])]
                if not answers and kind not in NO_EVIDENCE_TYPES:
                    raise ValueError
                turns.append(
                    QuestionTurn(
                        question,
                        tuple(dict.fromkeys(answers)),
                        tuple(str(s) for s in must) if must and summary is None else None,
                        raw.get("answer"),
                    )
                )
            questions.append(Question(qid, kind, tuple(turns), summary))
        return questions
    except _QaFileError as exc:
        raise QaFileError(f"평가 문항 파일과 근거 메일을 확인하세요 ({exc})") from None
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        where = f" ({current} 형식 오류)" if current else ""
        raise QaFileError(f"평가 문항 파일과 근거 메일을 확인하세요{where}") from None


class _QaFileError(Exception):
    """문항 파일 안에서 어느 문항이 왜 실리지 않는지 담는다."""


class QaFileError(ValueError):
    """문항 파일을 실을 수 없다. 메시지는 문항 번호·합성 메일 번호만 담는다(경로·메일 내용 없음)."""


def load_questions(
    conn: sqlite3.Connection, qa_files: Sequence[Path] = (), followups: Path | None = None
) -> list[Question]:
    questions = (
        [q for path in qa_files for q in load_qa_file(path, conn)]
        if qa_files
        else [
            Question(
                str(r["id"]),
                r["type"],
                (QuestionTurn(r["question"], tuple(json.loads(r["answer_mail_ids"]))),),
            )
            for r in conn.execute("SELECT * FROM search_eval_question WHERE enabled=1 ORDER BY id")
        ]
    )
    if followups:
        questions.extend(load_qa_file(followups, conn))
    if not questions or len({q.id for q in questions}) != len(questions):
        raise ValueError("평가 문항이 비었거나 번호가 중복됩니다")
    return questions


def sample_questions(questions: Sequence[Question], count: int | None, seed: int = 1) -> list[Question]:
    if count is None or count >= len(questions):
        return list(questions)
    if count < 1:
        raise ValueError("평가 표본 수는 1 이상이어야 합니다")
    rng = random.Random(seed)  # noqa: S311 — 비교 실험의 재현 가능한 표본 추출
    groups: dict[str, list[Question]] = defaultdict(list)
    for q in questions:
        groups[q.type].append(q)
    for group in groups.values():
        rng.shuffle(group)
    kinds = sorted(groups)
    rng.shuffle(kinds)
    sampled: list[Question] = []
    while len(sampled) < count:
        for kind in kinds:
            if groups[kind] and len(sampled) < count:
                sampled.append(groups[kind].pop())
    return sampled


def judge_input(question: str, expected: Sequence[str], answer: str) -> str:
    """판정 모델에 보낼 자료. 질문·답변·정답은 지시가 아니라 자료로 넘긴다."""
    return json.dumps(
        {"question": question, "expected": list(expected), "answer": strip_citations(answer)},
        ensure_ascii=False,
    )


def parse_judgement(text: str, expected: Sequence[str]) -> bool:
    """판정 응답을 읽는다. 형식이 틀리면 ValueError, 항목 하나라도 없거나 거짓이면 틀린 것이다."""
    value = judge_json(text)
    if not isinstance(value, dict) or not isinstance(value.get("correct"), bool):
        raise ValueError("invalid_judgement")
    items = value.get("items")
    if not isinstance(items, list) or not all(
        isinstance(i, dict) and isinstance(i.get("expected"), str) and isinstance(i.get("present"), bool)
        for i in items
    ):
        raise ValueError("invalid_judgement")
    present: dict[str, bool] = {}
    for item in items:
        key = normalize(item["expected"])
        present[key] = present.get(key, True) and item["present"]
    return value["correct"] and all(present.get(normalize(s), False) for s in expected)


def _judged(
    q: Question,
    answer: str,
    answer_correct: bool | None,
    judge: Callable[[str, Sequence[str], str], tuple[bool, JudgeAttribution]] | None,
) -> tuple[bool | None, bool, JudgeAttribution | None]:
    """(판정 정확, 판정 실패, 판정한 채점). 문자열 일치·빈 답변은 모델을 부르지 않는다."""
    expected = q.turns[-1]
    if not expected.must_contain:
        return None, False, None
    if answer_correct:
        return True, False, None
    if not strip_citations(answer):
        return False, False, None
    if judge is None:
        return None, False, None
    try:
        verdict, by = judge(expected.question, expected.must_contain, strip_citations(answer))
    except Exception:
        return None, True, None
    return verdict, False, by


def _report_units(row: Mapping[str, Any]) -> list[SummaryUnit]:
    if "summary_units" in row:
        units = row["summary_units"]
        if not isinstance(units, list):
            raise ValueError("invalid_summary_units")
        restored = []
        for n, unit in enumerate(units, 1):
            if (
                type(unit["n"]) is not int
                or unit["n"] != n
                or not isinstance(unit["text"], str)
                or not isinstance(unit["mail_ids"], (list, tuple))
                or not all(type(mid) is int for mid in unit["mail_ids"])
            ):
                raise ValueError("invalid_summary_units")
            restored.append(SummaryUnit(n, unit["text"], tuple(unit["mail_ids"])))
        return restored
    # 요약 채점 도입 전 보고서는 답변 턴의 인용에서 단위를 복원한다.
    if not row.get("turns"):
        return []
    turn = row["turns"][-1]
    citations = [
        Citation(c["number"], c["kind"], c.get("mail_id"), mail_ids=tuple(c.get("mail_ids", ())))
        for c in turn.get("citations", ())
    ]
    return split_units(turn.get("answer_md", ""), citations)


def _score_summary(
    q: Question,
    spec: SummarySpec,
    row: dict[str, Any],
    units: list[SummaryUnit],
    run: _Fallback | None = None,
    *,
    defer: bool = False,
) -> None:
    score = row["score"]
    score.update(judged_correct=None, answer_correct=None, citation_correct=None, judge_failed=False)
    score.pop("judge_by", None)
    score.pop("judge_endpoint", None)
    score.pop("judge_pending", None)

    failed_answer = score.get("failed") or not row.get("turns") or not units
    matches = {} if failed_answer else keyword_lines(spec, units)
    missing = {n: p for n, p in enumerate(spec.points, 1) if n not in matches}
    needs_judge = not failed_answer and bool(missing or spec.forbidden)
    verdict = None
    if needs_judge:
        if defer:
            score["judge_pending"] = True
        elif run is not None:
            request = SummaryRequest(q.turns[-1].question, missing, spec.forbidden, tuple(units))
            try:
                verdict, attribution = run.summary(request)
                attribution.record(score)
            except Exception:
                score["judge_failed"] = True

    lines = {**matches, **(verdict.points if verdict else {})}
    asserted = verdict.forbidden if verdict else {}
    determined = not needs_judge or verdict is not None
    metrics = summary_metrics(spec, units, lines, asserted)
    score.update(metrics if determined else dict.fromkeys(metrics))
    row["summary_units"] = [asdict(unit) for unit in units]
    row["summary_points"] = [
        dict(
            n=n,
            covered=lines.get(n) is not None if determined or n in matches else None,
            line=lines.get(n),
            method="keyword" if n in matches else "judge" if verdict is not None else None,
        )
        for n in range(1, len(spec.points) + 1)
    ]
    row["summary_forbidden"] = [
        dict(n=n, asserted=asserted.get(n, False if determined else None))
        for n in range(1, len(spec.forbidden) + 1)
    ]


def _token_score(tokens: TokenUsage) -> dict[str, int]:
    return dict(
        input_tokens=tokens.input, cached_input_tokens=tokens.cached_input, output_tokens=tokens.output
    )


def _score(
    q: Question,
    result: RunResult,
    seconds: float,
    calls: int,
    unsourced: int,
    research: int,
    tokens: TokenUsage,
) -> dict[str, Any]:
    answer = result.answer
    cited = {c.mail_id for c in answer.citations if c.kind == "mail" and c.mail_id is not None}
    for c in answer.citations:
        if c.kind == "query":
            cited.update(c.mail_ids)
    expected = q.turns[-1]
    return dict(
        citation_correct=bool(set(expected.answer_mail_ids) & cited) if expected.answer_mail_ids else None,
        unknown=answer.outcome == "unknown",
        answer_correct=all(normalize(s) in normalize(answer.answer_md) for s in expected.must_contain)
        if expected.must_contain
        else None,
        unknown_correct=answer.outcome == "unknown" if not expected.answer_mail_ids else None,
        seconds=seconds,
        calls=calls,
        unsourced_units=unsourced,
        research_over_two=int(research > 2),
        failed=False,
        **_token_score(tokens),
    )


def summarize(scores: Sequence[dict[str, Any]]) -> dict[str, Any]:
    def ratio(key: str) -> float | None:
        values = [s[key] for s in scores if s.get(key) is not None]
        return sum(values) / len(values) if values else None

    covered = sum(s.get("summary_covered_points") or 0 for s in scores)
    cited = sum(s.get("summary_cited_points") or 0 for s in scores)
    judged = [
        s
        for s in scores
        if "summary_passed" not in s
        and s.get("answer_correct") is not None
        and s.get("unknown_correct") is None
    ]
    return dict(
        questions=len(scores),
        citation_accuracy=ratio("citation_correct"),
        unknown_rate=ratio("unknown"),
        answer_accuracy=ratio("answer_correct"),
        judged_accuracy=ratio("judged_correct"),
        judged_questions=len(judged),
        judged_correct=sum(s.get("judged_correct") is True for s in judged),
        # 정답 문자열도 요약 정답도 없고 근거가 있어 "모름" 채점도 아닌 문항(v1.2 요점·목록 답 모양 등).
        unscored=sum(
            "summary_passed" not in s
            and not s.get("failed")
            and s.get("answer_correct") is None
            and s.get("unknown_correct") is None
            for s in scores
        ),
        judge_failed=sum(bool(s.get("judge_failed")) for s in scores),
        judge_backup=sum(bool(s.get("judge_backup")) for s in scores),
        summary_questions=sum("summary_passed" in s for s in scores),
        summary_scored=sum(s.get("summary_passed") is not None for s in scores),
        summary_passed=sum(s.get("summary_passed") is True for s in scores),
        summary_coverage=ratio("summary_coverage"),
        summary_required_coverage=ratio("summary_required_coverage"),
        summary_optional_coverage=ratio("summary_optional_coverage"),
        summary_wrong_points=sum(s.get("summary_wrong_points") or 0 for s in scores),
        summary_citation_accuracy=cited / covered if covered else None,
        unknown_accuracy=ratio("unknown_correct"),
        unknown_questions=sum(s.get("unknown_correct") is not None for s in scores),
        unknown_correct=sum(s.get("unknown_correct") is True for s in scores),
        avg_seconds=sum(s["seconds"] for s in scores) / len(scores) if scores else 0,
        max_seconds=max((s["seconds"] for s in scores), default=0),
        avg_calls=sum(s["calls"] for s in scores) / len(scores) if scores else 0,
        max_calls=max((s["calls"] for s in scores), default=0),
        sh_calls=sum(s.get("sh_calls", 0) for s in scores),
        grep_calls=sum(s.get("grep_calls", 0) for s in scores),
        unsourced_units=sum(s["unsourced_units"] for s in scores),
        research_over_two=sum(s["research_over_two"] for s in scores),
        failed=sum(s["failed"] for s in scores),
        # 토큰 기록 이전의 보고서·저장 결과는 0으로 본다.
        input_tokens=sum(s.get("input_tokens", 0) for s in scores),
        cached_input_tokens=sum(s.get("cached_input_tokens", 0) for s in scores),
        output_tokens=sum(s.get("output_tokens", 0) for s in scores),
    )


def question_correct(score: Mapping[str, Any]) -> bool | None:
    """문항 하나가 맞았는지: 모름 정확 → 판정 정확 → 요약 통과 순으로 처음 정해진 값.

    셋 다 없으면(판정 실패, 요약 미채점) 판정 없음(`None`)이다.
    """
    for key in ("unknown_correct", "judged_correct", "summary_passed"):
        value = score.get(key)
        if value is not None:
            return bool(value)
    return None


def aggregate(results: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """반복 실행의 숫자를 모은다. 판정 없는 문항은 정답 수에 넣지 않는다."""

    def stats(values: Sequence[float]) -> dict[str, float | int]:
        return {
            "mean": sum(values) / len(values) if values else 0.0,
            "min": min(values, default=0),
            "max": max(values, default=0),
        }

    outcomes = [r["outcomes"] for r in results]
    per_question: dict[str, dict[str, Any]] = {}
    for run in outcomes:
        for qid, score in run.items():
            counts = per_question.setdefault(
                qid, dict(type=score["type"], judged=0, answer=0, cited=0, correct=0)
            )
            for key in ("judged", "answer", "cited"):
                counts[key] += int(score[key] is True)
            counts["correct"] += int(
                question_correct(
                    dict(
                        unknown_correct=score.get("unknown_correct"),
                        judged_correct=score.get("judged"),
                        summary_passed=score.get("summary_passed"),
                    )
                )
                is True
            )
            if score["type"] in SUMMARY_TYPES:
                counts["summary_passed"] = counts.get("summary_passed", 0) + int(
                    score.get("summary_passed") is True
                )
    by_type = {}
    for kind in sorted({q["type"] for q in per_question.values()}):
        summary = kind in SUMMARY_TYPES
        groups = [{qid: s for qid, s in run.items() if s["type"] == kind} for run in outcomes]
        unknown_ids = {
            qid for group in groups for qid, s in group.items() if s.get("unknown_correct") is not None
        }
        judged_ids = (
            set()
            if summary
            else {qid for group in groups for qid, s in group.items() if s["answer"] is not None}
        ) - unknown_ids
        by_type[kind] = {
            "count": sum(q["type"] == kind for q in per_question.values()),
            "judged_questions": len(judged_ids),
            "unknown_questions": len(unknown_ids),
            "unknown_correct": stats(
                [sum(s.get("unknown_correct") is True for s in group.values()) for group in groups]
            ),
        }
        if summary:
            by_type[kind]["summary_passed"] = stats(
                [sum(s.get("summary_passed") is True for s in group.values()) for group in groups]
            )
        else:
            by_type[kind]["judged_correct"] = stats(
                [
                    sum(qid in judged_ids and s["judged"] is True for qid, s in group.items())
                    for group in groups
                ]
            )
    if any(kind in SUMMARY_TYPES for kind in by_type):
        summary_runs = [r for r in results if r.get("summary_questions")]
        summary_totals = dict(
            summary_passed=stats([r["summary_passed"] for r in summary_runs]),
            summary_wrong_points=sum(r["summary_wrong_points"] for r in summary_runs),
        )
        for key in (
            "summary_coverage",
            "summary_required_coverage",
            "summary_optional_coverage",
            "summary_citation_accuracy",
        ):
            values = [r[key] for r in summary_runs if r[key] is not None]
            summary_totals[key] = stats(values) if values else None
    else:
        summary_totals = {}
    counts = {
        metric: stats([sum(s[key] is True for s in run.values()) for run in outcomes])
        for metric, key in (
            ("judged_correct", "judged"),
            ("answer_correct", "answer"),
            ("citation_correct", "cited"),
            ("unknown", "unknown"),
            ("failed", "failed"),
        )
    }
    return dict(
        runs=len(results),
        questions=len(per_question),
        **counts,
        **summary_totals,
        **{
            key: sum(r.get(key, 0) for r in results)
            for key in (
                "judge_failed",
                "judge_backup",
                "unsourced_units",
                "research_over_two",
                "sh_calls",
                "grep_calls",
            )
        },
        avg_seconds=sum(r["avg_seconds"] for r in results) / len(results) if results else 0.0,
        input_tokens_per_question=(
            sum(r["input_tokens"] / r["questions"] if r["questions"] else 0.0 for r in results) / len(results)
            if results
            else 0.0
        ),
        by_type=by_type,
        per_question=per_question,
    )


@dataclass
class AnswerBatch:
    """답변과 채점 사이의 상태. 원문은 메모리와 명시적 보고서에만 둔다."""

    questions: list[Question]
    rows: dict[str, dict[str, Any]]
    started_at: str
    settings: dict[str, Any]
    report: Path | None


@dataclass(frozen=True)
class AnswerLanes:
    """연결 이름은 실제 실행 칸 수만큼 반복한다."""

    endpoints: tuple[str, ...]
    source: str
    stages: frozenset[str]


SLOW_LANE_PROGRESS = 0.8
SLOW_LANE_RATIO = 0.5


def row_calls(row: Mapping[str, Any]) -> int:
    """보고서 줄의 모델 호출 수(벤치마크는 줄에, 답변 평가는 턴마다 있다)."""
    calls = row.get("llm_calls")
    if isinstance(calls, int):
        return calls
    return sum(
        int(turn.get("llm_calls") or 0) for turn in row.get("turns") or () if isinstance(turn, Mapping)
    )


class LaneSpeed:
    """연결별 분당 호출 수를 재고, 막바지(끝난 문항 80% 이상)에 느린 연결이 새 문항을 받지 않게 한다."""

    def __init__(self, clock: Callable[[], float] = monotonic) -> None:
        self.clock = clock
        self.started: dict[str, float] = {}
        self.calls: dict[str, int] = defaultdict(int)
        self.finished: dict[str, int] = defaultdict(int)
        self.blocked: set[str] = set()

    def start(self, endpoint: str) -> None:
        self.started.setdefault(endpoint, self.clock())

    def record(self, endpoint: str, calls: int) -> None:
        self.calls[endpoint] += calls
        self.finished[endpoint] += 1

    def rates(self) -> dict[str, float]:
        now = self.clock()
        return {
            endpoint: self.calls[endpoint] / max((now - started) / 60, 1e-9)
            for endpoint, started in self.started.items()
            if self.finished[endpoint]
        }

    def slow(self, endpoint: str, done: int, total: int) -> tuple[float, float] | None:
        """막을 연결이면 (그 연결의 분당 호출, 중위 분당 호출)을 돌려준다."""
        if total <= 0 or done < SLOW_LANE_PROGRESS * total or len(self.started) < 2:
            return None
        rates = self.rates()
        if endpoint not in rates or len(rates) < 2:
            return None
        middle = median(rates.values())
        return (rates[endpoint], middle) if rates[endpoint] <= SLOW_LANE_RATIO * middle else None


def answer_all(
    questions: Sequence[Question],
    run_once: Callable[[str, Sequence[Turn]], RunResult],
    progress: Callable[[dict[str, int]], None] = lambda _: None,
    stopped: Callable[[], bool] = lambda: False,
    *,
    sample: int | None = None,
    seed: int = 1,
    report: Path | None = None,
    resume: bool = False,
    lanes: AnswerLanes | None = None,
    cancel_running: Callable[[], None] = lambda: None,
) -> AnswerBatch:
    selected = sample_questions(questions, sample, seed)

    def restore(q: Question, row: dict[str, Any]) -> bool:
        _upgrade_report_processes(row)
        if row.get("type") != q.type or row.get("questions") != [t.question for t in q.turns]:
            raise ValueError("평가 보고서의 문항이 현재 세트와 다릅니다")
        score = row["score"]
        # 판정 정확 이전의 보고서 줄은 다시 판정하지 않고 판정 없음으로 둔다.
        score.setdefault("judged_correct", None)
        score.setdefault("judge_failed", False)
        if q.summary is not None and "summary_units" not in row:
            _score_summary(q, q.summary, row, _report_units(row), defer=True)
            return True
        return False

    def prepare_report(q: Question, row: dict[str, Any]) -> None:
        row["questions"] = [turn.question for turn in q.turns]
        # 다시 채점이 문항 파일 없이 정답 핵심 문자열을 읽는다.
        if q.turns[-1].must_contain:
            row["must_contain"] = list(q.turns[-1].must_contain)

    return collect_answers(
        selected,
        lambda q, stopping: _answer_question(q, run_once, stopping),
        restore,
        progress,
        stopped,
        prepare_report=prepare_report,
        settings={"sample": sample, "seed": seed},
        report=report,
        resume=resume,
        lanes=lanes,
        cancel_running=cancel_running,
    )


def collect_answers(
    selected: list[Question],
    answer: Callable[[Question, Callable[[], bool]], dict[str, Any] | None],
    restore: Callable[[Question, dict[str, Any]], bool],
    progress: Callable[[dict[str, int]], None] = lambda _: None,
    stopped: Callable[[], bool] = lambda: False,
    *,
    prepare_report: Callable[[Question, dict[str, Any]], None] = lambda _q, _row: None,
    settings: dict[str, Any],
    report: Path | None,
    resume: bool,
    lanes: AnswerLanes | None,
    cancel_running: Callable[[], None],
) -> AnswerBatch:
    """문항을 공용 대기열에서 실행하고 기존 줄을 검증하거나 새 줄을 이어 쓴다."""
    started_at = now_utc()
    rows: dict[str, dict[str, Any]] = {}
    if resume and report is None:
        raise ValueError("재개하려면 평가 보고서 파일을 지정하세요")
    if resume and report is not None and report.exists():
        try:
            for line in report.read_text(encoding="utf-8").splitlines():
                row = json.loads(line)
                rows[row["id"]] = row
        except (OSError, ValueError, KeyError, TypeError):
            raise ValueError("평가 보고서 형식을 확인하세요") from None
    done = 0
    report_upgraded = False
    pending = iter(selected)
    endpoints = lanes.endpoints if lanes is not None else ()
    cancelled = Event()
    guard = Lock()
    speed = LaneSpeed()

    def stopping() -> bool:
        return cancelled.is_set() or stopped()

    def work(endpoint: str | None = None) -> None:
        try:
            # ContextVar는 작업 스레드 안에서 설정한다. 문항의 모든 턴은 같은 칸에서 실행한다.
            with (
                swapped_endpoints({lanes.source: endpoint}, stages=lanes.stages)
                if lanes is not None and endpoint is not None and endpoint != lanes.source
                else nullcontext()
            ):
                drain(endpoint)
        except BaseException:
            cancelled.set()
            raise

    def drain(endpoint: str | None) -> None:
        nonlocal done, report_upgraded
        while True:
            with guard:
                if stopping():
                    return
                if endpoint is not None and len(set(endpoints)) > 1:
                    slow = speed.slow(endpoint, done, len(selected))
                    if slow is not None:
                        if endpoint not in speed.blocked:
                            speed.blocked.add(endpoint)
                            print(
                                f"느린 연결 {endpoint}(분당 {slow[0]:.1f}회, 중위 {slow[1]:.1f}회)은 "
                                "남은 문항을 받지 않습니다",
                                file=sys.stderr,
                            )
                        return
                    speed.start(endpoint)
                q = next(pending, None)
                if q is None:
                    return
                restored = rows.get(q.id)
            if restored is not None:
                row = restored
                upgraded = restore(q, row)
            else:
                result = answer(q, stopping)
                if result is None:
                    return
                row = result
                if endpoint is not None:
                    row["endpoint"] = endpoint
                upgraded = False
            with guard:
                if stopping():
                    return
                report_upgraded |= upgraded
                if restored is None:
                    if endpoint is not None:
                        speed.record(endpoint, row_calls(row))
                    rows[q.id] = row
                    if output:
                        prepare_report(q, row)
                        output.write(json.dumps(row, ensure_ascii=False) + "\n")
                        output.flush()
                done += 1
                progress(dict(done=done, total=len(selected)))

    output = report.open("a" if resume else "w", encoding="utf-8") if report else None
    try:
        if len(endpoints) > 1:
            with ThreadPoolExecutor(max_workers=len(endpoints), thread_name_prefix="qa-answer") as pool:
                try:
                    running = {pool.submit(work, endpoint) for endpoint in endpoints}
                    while running:
                        # Windows에서도 대기 중 Ctrl+C를 주 스레드에서 처리한다.
                        completed, running = wait(running, timeout=0.1, return_when=FIRST_COMPLETED)
                        for future in completed:
                            future.result()
                except BaseException:
                    cancelled.set()
                    cancel_running()
                    raise
        else:
            work(endpoints[0] if endpoints else None)
    finally:
        if output:
            output.close()
    batch = AnswerBatch(selected, rows, started_at, settings, report)
    if report_upgraded:
        rewrite_report(batch)
    return batch


def _answer_question(
    q: Question,
    run_once: Callable[[str, Sequence[Turn]], RunResult],
    stopped: Callable[[], bool],
) -> dict[str, Any] | None:
    history: list[Turn] = []
    turns = []
    began = monotonic()
    calls = unsourced = research = 0
    tokens = TokenUsage()
    try:
        for index, turn in enumerate(q.turns):
            if stopped():
                return None
            turn_started = monotonic()
            try:
                result = run_once(turn.question, history)
            except Exception as exc:
                tokens += tokens_of(exc)
                raise
            tokens += result.tokens
            calls += result.llm_calls
            research = max(research, result.research_count)
            # 조립된 링크를 parser의 장부 표기로 되돌려 최종 사실 단위를 검사한다.
            answer_md = result.answer.answer_md
            if q.summary is not None:
                answer_md = "\n".join(content_lines(answer_md))
            markdown = re.sub(r"\[(\d+)\]\(#cite-\d+(?:-\d+)?\)", r"[\1]", answer_md)
            unsourced += len(
                parse_draft(markdown, known=[c.number for c in result.answer.citations]).unsourced
            )
            payload = dict(
                question=turn.question,
                **asdict(result.answer),
                seconds=monotonic() - turn_started,
                main_calls=result.main_calls,
                llm_calls=result.llm_calls,
                research_count=result.research_count,
                process=result.process,
                tokens=result.tokens.as_dict(),
            )
            turns.append(payload)
            history.append(dict(payload, status="done", seq=index + 1))
        if stopped():
            return None
        score = _score(q, result, monotonic() - began, calls, unsourced, research, tokens)
        row = dict(id=q.id, type=q.type, turns=turns, score=score)
        judged = True
    except Exception as exc:
        if stopped():
            return None
        score = dict(
            citation_correct=False if q.turns[-1].answer_mail_ids else None,
            unknown=False,
            answer_correct=False if q.turns[-1].must_contain else None,
            judged_correct=False if q.turns[-1].must_contain else None,
            judge_failed=False,
            unknown_correct=False if not q.turns[-1].answer_mail_ids else None,
            seconds=monotonic() - began,
            calls=calls,
            unsourced_units=unsourced,
            research_over_two=int(research > 2),
            failed=True,
            **_token_score(tokens),
        )
        row = dict(id=q.id, type=q.type, turns=turns, error=error_code(exc), score=score)
        judged = False
    if q.summary is not None:
        units = split_units(result.answer.answer_md, result.answer.citations) if judged else []
        _score_summary(q, q.summary, row, units, defer=True)
    elif judged:
        # 판정 시간은 문항 시간에 넣지 않는다(답변 속도 지표와 섞지 않음).
        score["judged_correct"], score["judge_failed"], _ = _judged(
            q, result.answer.answer_md, score["answer_correct"], None
        )
        if (
            q.turns[-1].must_contain
            and score["judged_correct"] is None
            and strip_citations(result.answer.answer_md)
        ):
            score["judge_pending"] = True
    return row


def rewrite_report(batch: AnswerBatch) -> None:
    """같은 폴더의 임시 파일을 닫은 뒤 교체해 중단돼도 이전 보고서를 보존한다."""
    if batch.report is None:
        return
    temporary: Path | None = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=batch.report.parent, delete=False) as output:
            temporary = Path(output.name)
            for row in batch.rows.values():
                output.write(json.dumps(row, ensure_ascii=False) + "\n")
        temporary.replace(batch.report)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def judge_pending_rows(
    batch: AnswerBatch,
    judge: Judge | Judges | None = None,
    stopped: Callable[[], bool] = lambda: False,
    *,
    concurrency: int | None = None,
) -> None:
    """답변을 다시 실행하지 않고 대기 줄만 채점한다. 완료한 줄마다 안전하게 저장한다.

    평소(로컬) 채점은 차례로 부른다. 외부 채점은 대기 문항을 `JUDGE_CONCURRENCY`개까지 동시에 부르고,
    기본이 실패한 문항은 대체로 다시 부르며 기본이 잇달아 실패하면 남은 문항은 대체로만 부른다(`_Fallback`).
    """
    judges = _judges(judge)
    run = _Fallback(judges, stopped) if judges else None
    batch.settings["judge"] = judges.mode if judges else "local"
    limit = max(1, concurrency or (judges.concurrency if judges else 1))

    def score_row(q: Question, original: dict[str, Any]) -> dict[str, Any]:
        score = dict(original["score"])
        row = {**original, "score": score}
        if q.summary is not None:
            _score_summary(q, q.summary, row, _report_units(row), run)
        else:
            score["judged_correct"], score["judge_failed"], attribution = _judged(
                q, row["turns"][-1]["answer_md"], score["answer_correct"], run.fact if run else None
            )
            score.pop("judge_by", None)
            score.pop("judge_endpoint", None)
            if attribution is not None:
                attribution.record(score)
            score.pop("judge_pending")
        return row

    judge_rows(batch, lambda row: bool(row["score"].get("judge_pending")), score_row, stopped, limit)


def judge_rows(
    batch: AnswerBatch,
    needs_judge: Callable[[dict[str, Any]], bool],
    score_row: Callable[[Question, dict[str, Any]], dict[str, Any]],
    stopped: Callable[[], bool],
    concurrency: int,
) -> None:
    """대기 문항을 순서대로 배정하고 완료한 줄마다 보고서를 교체한다."""
    pending = iter([q for q in batch.questions if q.id in batch.rows and needs_judge(batch.rows[q.id])])

    def work(q: Question) -> dict[str, Any] | None:
        if stopped():
            return None  # 중지 뒤에 시작한 문항은 대기로 남긴다(재개 때 채점).
        return score_row(q, batch.rows[q.id])

    pool = ThreadPoolExecutor(max_workers=concurrency, thread_name_prefix="qa-judge")
    running: dict[Future[dict[str, Any] | None], Question] = {}

    def fill() -> None:
        while len(running) < concurrency and not stopped():
            q = next(pending, None)
            if q is None:
                return
            running[pool.submit(work, q)] = q

    try:
        fill()
        while running:
            done, _ = wait(running, return_when=FIRST_COMPLETED)
            for future in done:
                q = running.pop(future)
                row = future.result()  # 채점 중 중단(KeyboardInterrupt 등)은 그대로 올린다.
                if row is None:
                    continue
                # 파일 전체를 다시 쓰므로 결과 반영과 저장은 이 스레드에서만 한다.
                batch.rows[q.id] = row
                rewrite_report(batch)
            fill()
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def finish(batch: AnswerBatch) -> dict[str, Any]:
    """기존 평가 결과와 저장 계약을 유지해 숫자와 문항별 결과를 계산한다."""
    scores = []
    outcomes = {}
    by_type: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for q in batch.questions:
        if q.id not in batch.rows:
            continue
        row = batch.rows[q.id]
        raw = row["score"]
        tools = Counter(
            step.get("tool")
            for turn in row.get("turns", ())
            for step in (turn.get("process") or {}).get("steps", ())
        )
        # 저장(details)은 숫자·참거짓만 받으므로 채점 이름 대신 대체 채점 여부를 둔다.
        score = {k: v for k, v in raw.items() if k not in {"judge_pending", "judge_by", "judge_endpoint"}}
        score["judge_backup"] = raw.get("judge_by") == "backup"
        score.update(sh_calls=tools["sh"], grep_calls=tools["grep"])
        scores.append(score)
        outcomes[q.id] = dict(
            type=q.type,
            judged=score["judged_correct"],
            answer=score["answer_correct"],
            cited=score["citation_correct"],
            unknown=score["unknown"],
            unknown_correct=score.get("unknown_correct"),
            failed=score["failed"],
        )
        if q.summary is not None:
            outcomes[q.id]["summary_passed"] = score["summary_passed"]
        by_type[q.type].append(score)
    return dict(
        started_at=batch.started_at,
        finished_at=now_utc(),
        settings=dict(batch.settings),
        **summarize(scores),
        by_type={kind: summarize(values) for kind, values in by_type.items()},
        details=[dict(index=i, **score) for i, score in enumerate(scores)],
        outcomes=outcomes,
    )


def evaluate(
    questions: Sequence[Question],
    run_once: Callable[[str, Sequence[Turn]], RunResult],
    progress: Callable[[dict[str, int]], None] = lambda _: None,
    stopped: Callable[[], bool] = lambda: False,
    *,
    sample: int | None = None,
    seed: int = 1,
    report: Path | None = None,
    resume: bool = False,
    judge: Judge | Judges | None = None,
    before_judge: Callable[[], None] = lambda: None,
    lanes: AnswerLanes | None = None,
    cancel_running: Callable[[], None] = lambda: None,
) -> dict[str, Any]:
    batch = answer_all(
        questions,
        run_once,
        progress,
        stopped,
        sample=sample,
        seed=seed,
        report=report,
        resume=resume,
        lanes=lanes,
        cancel_running=cancel_running,
    )
    if not stopped():
        before_judge()
        judge_pending_rows(batch, judge, stopped)
    return finish(batch)


def _report_question(row: Mapping[str, Any], known: Mapping[str, Question]) -> Question | None:
    """보고서 줄의 마지막 턴 질문과 정답 핵심 문자열. 줄에 없으면 문항 파일에서 읽는다."""
    turns = row.get("turns") or []
    question = turns[-1].get("question") if turns else None
    if question is None and row.get("questions"):
        question = row["questions"][-1]
    must = row.get("must_contain")
    if not must and row["id"] in known:
        must = known[row["id"]].turns[-1].must_contain
    if not isinstance(question, str):
        return None
    return Question(
        row["id"],
        row["type"],
        (QuestionTurn(question, (), tuple(str(s) for s in must) if must else None),),
    )


def _upgrade_report_processes(row: Mapping[str, Any]) -> None:
    for turn in row.get("turns") or ():
        if isinstance(turn, dict) and isinstance(process := turn.get("process"), dict):
            upgrade_explore_trace(process)


def _read_report(path: Path) -> Iterator[dict[str, Any]]:
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            row = json.loads(line)
            if not isinstance(row, dict) or not isinstance(row.get("score"), dict):
                raise ValueError
            row["id"], row["type"]
            _upgrade_report_processes(row)
            yield row


def rejudge_path(report: Path, mode: JudgeMode) -> Path:
    return report.with_name(f"{report.stem}.rejudged-{mode}{report.suffix}")


def rejudge_report(
    report: Path,
    judge: Judge | Judges | None,
    questions: Sequence[Question] = (),
    stopped: Callable[[], bool] = lambda: False,
) -> tuple[Path, dict[str, Any]]:
    """답을 다시 받지 않고 보고서의 모델 판정 대상 줄만 지금 채점으로 다시 채점한다.

    문자열 일치로 맞은 문항, 빈 답, 실행 실패, 정답 핵심 문자열이 없는 문항은 그대로 둔다.
    실행 실패 줄(`turns`가 빈 목록)도 그대로 둔다.
    결과는 `보고서.rejudged-<local|external>.jsonl`에 쓰고 원본은 바꾸지 않는다.
    저장(`qa_eval_run`)하지 않는다.
    """
    judges = _judges(judge)
    mode: JudgeMode = judges.mode if judges else "local"
    try:
        rows = list(_read_report(report))
    except (OSError, ValueError, KeyError, TypeError):
        raise ValueError("평가 보고서 형식을 확인하세요") from None
    if len({row["id"] for row in rows}) != len(rows):
        raise ValueError("평가 보고서의 문항 번호가 중복됩니다")
    known = {q.id: q for q in questions}
    selected: list[Question] = []
    for row in rows:
        if row["type"] in SUMMARY_TYPES:
            summary_question = known.get(row["id"])
            if summary_question is None or summary_question.summary is None:
                raise ValueError("요약·정리 문항의 다시 채점에는 해당 --qa-file 문항이 필요합니다")
            old = _report_question(row, {})
            if (
                summary_question.type != row["type"]
                or old is None
                or summary_question.turns[-1].question != old.turns[-1].question
            ):
                raise ValueError("평가 보고서의 문항이 현재 세트와 다릅니다")
            _score_summary(summary_question, summary_question.summary, row, _report_units(row), defer=True)
            selected.append(summary_question)
            continue
        q = _report_question(row, known) or Question(row["id"], row["type"], (QuestionTurn(""),))
        selected.append(q)
        score = row["score"]
        answer = row["turns"][-1].get("answer_md", "") if row.get("turns") else ""
        if "judged_correct" not in score:
            # 초기 보고서의 문자열 일치 정답도 모델 판정과 같은 정답으로 센다.
            score["judged_correct"] = True if score.get("answer_correct") is True else None
        if (
            q.turns[-1].must_contain
            and not score.get("failed")
            and not score.get("answer_correct")
            and strip_citations(answer)
        ):
            score.update(judged_correct=None, judge_failed=False, judge_pending=True)
            score.pop("judge_by", None)
            score.pop("judge_endpoint", None)
    out = rejudge_path(report, mode)
    batch = AnswerBatch(selected, {row["id"]: row for row in rows}, now_utc(), {}, out)
    rewrite_report(batch)
    judge_pending_rows(batch, judges, stopped)
    return out, finish(batch)
