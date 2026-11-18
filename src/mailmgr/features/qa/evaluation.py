"""답변 평가. 내용은 명시적 보고서에만 쓰고 집계·진행·저장은 숫자로 제한한다."""

import json
import random
import re
import sqlite3
from collections import defaultdict
from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import asdict, dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock
from time import monotonic
from typing import Any, Literal

from mailmgr.core.store import now_utc
from mailmgr.features.qa.domain.answer import parse_draft
from mailmgr.features.qa.domain.context import Turn
from mailmgr.features.qa.graph import RunResult
from mailmgr.features.qa.ports import TokenUsage
from mailmgr.features.qa.runner import error_code, tokens_of

Judge = Callable[[str, Sequence[str], str], bool | None]
"""질문·정답 핵심 문자열·출처 링크를 뺀 답변을 받아 같은 뜻을 모두 담았는지 판정한다. 실패는 예외로 알린다."""

JudgeMode = Literal["local", "external"]
JudgeBy = Literal["local", "external", "backup"]

JUDGE_CONCURRENCY = 4
"""외부 채점에서 동시에 부르는 채점 수. CLI 호출은 한 번에 6~8초가 걸린다. 평소(로컬) 채점은 차례로 한다."""

JUDGE_SWITCH_AFTER = 2
"""외부 기본 채점이 잇달아 이만큼 실패하면 남은 문항은 처음부터 대체 채점으로 부른다."""


@dataclass(frozen=True)
class Judges:
    """채점 방식과 그 채점. 평소(`local`)는 기본 하나를 차례로, 외부(`external`)는 기본이 실패한 문항만
    대체로 다시 부르고 `JUDGE_CONCURRENCY`개까지 동시에 부른다."""

    primary: Judge
    backup: Judge | None = None
    mode: JudgeMode = "local"

    @property
    def concurrency(self) -> int:
        return JUDGE_CONCURRENCY if self.mode == "external" else 1


class _Fallback:
    """한 채점 단계 동안의 대체 규칙. 여러 스레드가 함께 부른다."""

    def __init__(self, judges: Judges) -> None:
        self.judges = judges
        self.lock = Lock()
        self.failures = 0
        self.switched = False

    def __call__(self, question: str, expected: Sequence[str], answer: str) -> tuple[bool, JudgeBy]:
        backup = self.judges.backup if self.judges.mode == "external" else None
        with self.lock:
            use_primary = backup is None or not self.switched
        if use_primary:
            try:
                verdict = self.judges.primary(question, expected, answer)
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
                return bool(verdict), self.judges.mode
        if backup is None:  # 기본만 있으면 위에서 예외를 다시 던진다
            raise RuntimeError("judge_failed")
        verdict = backup(question, expected, answer)
        if verdict is None:
            raise ValueError("judge_no_verdict")
        return bool(verdict), "backup"


def _judges(judge: Judge | Judges | None) -> Judges | None:
    if judge is None or isinstance(judge, Judges):
        return judge
    return Judges(judge)


@dataclass(frozen=True)
class QuestionTurn:
    question: str
    answer_mail_ids: tuple[int, ...] = ()
    must_contain: tuple[str, ...] | None = None


@dataclass(frozen=True)
class Question:
    id: str
    type: str
    turns: tuple[QuestionTurn, ...]


def load_qa_file(path: Path, conn: sqlite3.Connection) -> list[Question]:
    """배포본의 합성 ID는 옆 messages.jsonl의 Message-ID를 거쳐 현재 DB 번호로 푼다."""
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
        if not isinstance(payload, list):
            raise ValueError
        questions = []
        seen = set()
        for value in payload:
            qid, kind = value["id"], value["type"]
            if not isinstance(qid, str) or not qid or qid in seen or not isinstance(kind, str) or not kind:
                raise ValueError
            seen.add(qid)
            raw_turns = value["turns"] if kind == "followup" else [value]
            if not isinstance(raw_turns, list) or len(raw_turns) != (2 if kind == "followup" else 1):
                raise ValueError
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
                answers = []
                for evidence in raw.get("evidence", []):
                    mid = stored.get(
                        message_ids.get(evidence["message_id"], evidence["message_id"]).strip().casefold()
                    )
                    if mid is None:
                        raise ValueError
                    answers.append(mid)
                if not answers and kind != "unresolved":
                    raise ValueError
                turns.append(
                    QuestionTurn(
                        question,
                        tuple(dict.fromkeys(answers)),
                        tuple(str(s) for s in must) if must else None,
                    )
                )
            questions.append(Question(qid, kind, tuple(turns)))
        return questions
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        raise ValueError("평가 문항 파일과 근거 메일을 확인하세요") from None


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


def _normalize(text: str) -> str:
    """출처 링크·강조 표시·숫자 천 단위 쉼표·공백·대소문자 차이만 무시한다."""
    text = re.sub(r"\[\d+\]\(#cite-[^)]*\)", "", text)
    text = re.sub(r"\*\*|__|`", "", text)
    text = re.sub(r"(?<=\d),(?=\d{3}(?!\d))", "", text)
    return re.sub(r"\s+", "", text).casefold()


def strip_citations(text: str) -> str:
    """판정 입력용으로 조립된 출처 링크와 장부 표기 근거 번호를 뺀다."""
    text = re.sub(r"\[\d+\]\(#cite-[^)]*\)", "", text)
    return re.sub(r"\[\d+(?:\s*,\s*\d+)*\]", "", text).strip()


def judge_input(question: str, expected: Sequence[str], answer: str) -> str:
    """판정 모델에 보낼 자료. 질문·답변·정답은 지시가 아니라 자료로 넘긴다."""
    return json.dumps(
        {"question": question, "expected": list(expected), "answer": strip_citations(answer)},
        ensure_ascii=False,
    )


def parse_judgement(text: str, expected: Sequence[str]) -> bool:
    """판정 응답을 읽는다. 형식이 틀리면 ValueError, 항목 하나라도 없거나 거짓이면 틀린 것이다."""
    # CLI 모델은 "JSON 하나만"이라고 해도 코드 블록으로 감싸기도 한다. 감싼 것만 벗긴다.
    fenced = re.fullmatch(r"\s*```(?:json)?\s*\n(.*?)\n?\s*```\s*", text, re.DOTALL)
    value = json.loads(fenced.group(1) if fenced else text)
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
        key = _normalize(item["expected"])
        present[key] = present.get(key, True) and item["present"]
    return value["correct"] and all(present.get(_normalize(s), False) for s in expected)


def _judged(
    q: Question,
    answer: str,
    answer_correct: bool | None,
    judge: Callable[[str, Sequence[str], str], tuple[bool, JudgeBy]] | None,
) -> tuple[bool | None, bool, JudgeBy | None]:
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
        answer_correct=all(_normalize(s) in _normalize(answer.answer_md) for s in expected.must_contain)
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

    return dict(
        questions=len(scores),
        citation_accuracy=ratio("citation_correct"),
        unknown_rate=ratio("unknown"),
        answer_accuracy=ratio("answer_correct"),
        judged_accuracy=ratio("judged_correct"),
        judge_failed=sum(bool(s.get("judge_failed")) for s in scores),
        judge_backup=sum(bool(s.get("judge_backup")) for s in scores),
        unknown_accuracy=ratio("unknown_correct"),
        avg_seconds=sum(s["seconds"] for s in scores) / len(scores) if scores else 0,
        max_seconds=max((s["seconds"] for s in scores), default=0),
        avg_calls=sum(s["calls"] for s in scores) / len(scores) if scores else 0,
        max_calls=max((s["calls"] for s in scores), default=0),
        unsourced_units=sum(s["unsourced_units"] for s in scores),
        research_over_two=sum(s["research_over_two"] for s in scores),
        failed=sum(s["failed"] for s in scores),
        # 토큰 기록 이전의 보고서·저장 결과는 0으로 본다.
        input_tokens=sum(s.get("input_tokens", 0) for s in scores),
        cached_input_tokens=sum(s.get("cached_input_tokens", 0) for s in scores),
        output_tokens=sum(s.get("output_tokens", 0) for s in scores),
    )


def aggregate(results: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """반복 실행의 숫자를 모은다. 판정 없는 문항은 정답 수에 넣지 않는다."""

    def stats(values: Sequence[int]) -> dict[str, float | int]:
        return {
            "mean": sum(values) / len(values) if values else 0.0,
            "min": min(values, default=0),
            "max": max(values, default=0),
        }

    outcomes = [r["outcomes"] for r in results]
    per_question: dict[str, dict[str, Any]] = {}
    for run in outcomes:
        for qid, score in run.items():
            counts = per_question.setdefault(qid, dict(type=score["type"], judged=0, answer=0, cited=0))
            for key in ("judged", "answer", "cited"):
                counts[key] += int(score[key] is True)
    by_type = {}
    for kind in sorted({q["type"] for q in per_question.values()}):
        by_type[kind] = dict(
            count=sum(q["type"] == kind for q in per_question.values()),
            judged_correct=stats(
                [sum(s["type"] == kind and s["judged"] is True for s in run.values()) for run in outcomes]
            ),
        )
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
        **{
            key: sum(r.get(key, 0) for r in results)
            for key in ("judge_failed", "judge_backup", "unsourced_units", "research_over_two")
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
) -> AnswerBatch:
    selected = sample_questions(questions, sample, seed)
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
    output = report.open("a" if resume else "w", encoding="utf-8") if report else None
    try:
        for q in selected:
            if stopped():
                break
            if q.id in rows:
                row = rows[q.id]
                if row.get("type") != q.type or row.get("questions") != [t.question for t in q.turns]:
                    raise ValueError("평가 보고서의 문항이 현재 세트와 다릅니다")
                score = row["score"]
                # 판정 정확 이전의 보고서 줄은 다시 판정하지 않고 판정 없음으로 둔다.
                score.setdefault("judged_correct", None)
                score.setdefault("judge_failed", False)
            else:
                history: list[Turn] = []
                turns = []
                began = monotonic()
                calls = unsourced = research = 0
                tokens = TokenUsage()
                try:
                    for index, turn in enumerate(q.turns):
                        if stopped():
                            break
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
                        markdown = re.sub(
                            r"\[(\d+)\]\(#cite-\d+(?:-\d+)?\)", r"[\1]", result.answer.answer_md
                        )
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
                        break
                    score = _score(q, result, monotonic() - began, calls, unsourced, research, tokens)
                    row = dict(id=q.id, type=q.type, turns=turns, score=score)
                    judged = True
                except Exception as exc:
                    if stopped():
                        break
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
                if judged:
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
                rows[q.id] = row
                if output:
                    row["questions"] = [turn.question for turn in q.turns]
                    # 다시 채점(`rejudge_report`)이 문항 파일 없이 정답 핵심 문자열을 읽는다.
                    if q.turns[-1].must_contain:
                        row["must_contain"] = list(q.turns[-1].must_contain)
                    output.write(json.dumps(row, ensure_ascii=False) + "\n")
                    output.flush()
            done += 1
            progress(dict(done=done, total=len(selected)))
    finally:
        if output:
            output.close()
    return AnswerBatch(selected, rows, started_at, {"sample": sample, "seed": seed}, report)


def _rewrite_report(batch: AnswerBatch) -> None:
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
    run = _Fallback(judges) if judges else None
    batch.settings["judge"] = judges.mode if judges else "local"
    pending = iter(
        [q for q in batch.questions if q.id in batch.rows and batch.rows[q.id]["score"].get("judge_pending")]
    )
    limit = max(1, concurrency or (judges.concurrency if judges else 1))

    def work(q: Question) -> tuple[bool | None, bool, JudgeBy | None] | None:
        if stopped():
            return None  # 중지 뒤에 시작한 문항은 대기로 남긴다(재개 때 채점).
        row = batch.rows[q.id]
        return _judged(q, row["turns"][-1]["answer_md"], row["score"]["answer_correct"], run)

    pool = ThreadPoolExecutor(max_workers=limit, thread_name_prefix="qa-judge")
    running: dict[Future[tuple[bool | None, bool, JudgeBy | None] | None], Question] = {}

    def fill() -> None:
        while len(running) < limit and not stopped():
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
                outcome = future.result()  # 채점 중 중단(KeyboardInterrupt 등)은 그대로 올린다.
                if outcome is None:
                    continue
                score = batch.rows[q.id]["score"]
                score["judged_correct"], score["judge_failed"], by = outcome
                if by is None:
                    score.pop("judge_by", None)
                else:
                    score["judge_by"] = by
                score.pop("judge_pending")
                # 파일 전체를 다시 쓰므로 결과 반영과 저장은 이 스레드에서만 한다.
                _rewrite_report(batch)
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
        raw = batch.rows[q.id]["score"]
        # 저장(details)은 숫자·참거짓만 받으므로 채점 이름 대신 대체 채점 여부를 둔다.
        score = {k: v for k, v in raw.items() if k not in {"judge_pending", "judge_by"}}
        score["judge_backup"] = raw.get("judge_by") == "backup"
        scores.append(score)
        outcomes[q.id] = dict(
            type=q.type,
            judged=score["judged_correct"],
            answer=score["answer_correct"],
            cited=score["citation_correct"],
            unknown=score["unknown"],
            failed=score["failed"],
        )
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
) -> dict[str, Any]:
    batch = answer_all(
        questions, run_once, progress, stopped, sample=sample, seed=seed, report=report, resume=resume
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


def _read_report(path: Path) -> Iterator[dict[str, Any]]:
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            row = json.loads(line)
            if not isinstance(row, dict) or not isinstance(row.get("score"), dict):
                raise ValueError
            row["id"], row["type"]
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
        q = _report_question(row, known) or Question(row["id"], row["type"], (QuestionTurn(""),))
        selected.append(q)
        score = row["score"]
        answer = row["turns"][-1].get("answer_md", "") if row.get("turns") else ""
        if (
            q.turns[-1].must_contain
            and not score.get("failed")
            and not score.get("answer_correct")
            and strip_citations(answer)
        ):
            score.update(judged_correct=None, judge_failed=False, judge_pending=True)
            score.pop("judge_by", None)
    out = rejudge_path(report, mode)
    batch = AnswerBatch(selected, {row["id"]: row for row in rows}, now_utc(), {}, out)
    _rewrite_report(batch)
    judge_pending_rows(batch, judges, stopped)
    return out, finish(batch)
