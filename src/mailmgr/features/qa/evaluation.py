"""답변 평가. 내용은 명시적 보고서에만 쓰고 집계·진행·저장은 숫자로 제한한다."""

import json
import random
import re
import sqlite3
from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from time import monotonic
from typing import Any

from mailmgr.core.store import now_utc
from mailmgr.features.qa.domain.answer import parse_draft
from mailmgr.features.qa.domain.context import Turn
from mailmgr.features.qa.graph import RunResult
from mailmgr.features.qa.runner import error_code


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
    conn: sqlite3.Connection, qa_file: Path | None = None, followups: Path | None = None
) -> list[Question]:
    questions = (
        load_qa_file(qa_file, conn)
        if qa_file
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


def _score(
    q: Question, result: RunResult, seconds: float, calls: int, unsourced: int, research: int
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
        unknown_correct=answer.outcome == "unknown" if q.type == "unresolved" else None,
        seconds=seconds,
        calls=calls,
        unsourced_units=unsourced,
        research_over_two=int(research > 2),
        failed=False,
    )


def summarize(scores: Sequence[dict[str, Any]]) -> dict[str, Any]:
    def ratio(key: str) -> float | None:
        values = [s[key] for s in scores if s[key] is not None]
        return sum(values) / len(values) if values else None

    return dict(
        questions=len(scores),
        citation_accuracy=ratio("citation_correct"),
        unknown_rate=ratio("unknown"),
        answer_accuracy=ratio("answer_correct"),
        unknown_accuracy=ratio("unknown_correct"),
        avg_seconds=sum(s["seconds"] for s in scores) / len(scores) if scores else 0,
        max_seconds=max((s["seconds"] for s in scores), default=0),
        avg_calls=sum(s["calls"] for s in scores) / len(scores) if scores else 0,
        max_calls=max((s["calls"] for s in scores), default=0),
        unsourced_units=sum(s["unsourced_units"] for s in scores),
        research_over_two=sum(s["research_over_two"] for s in scores),
        failed=sum(s["failed"] for s in scores),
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
) -> dict[str, Any]:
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
    scores: list[dict[str, Any]] = []
    by_type: dict[str, list[dict[str, Any]]] = defaultdict(list)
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
            else:
                history: list[Turn] = []
                turns = []
                began = monotonic()
                calls = unsourced = research = 0
                try:
                    for index, turn in enumerate(q.turns):
                        if stopped():
                            break
                        turn_started = monotonic()
                        result = run_once(turn.question, history)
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
                        )
                        turns.append(payload)
                        history.append(dict(payload, status="done", seq=index + 1))
                    if stopped():
                        break
                    score = _score(q, result, monotonic() - began, calls, unsourced, research)
                    row = dict(id=q.id, type=q.type, turns=turns, score=score)
                except Exception as exc:
                    if stopped():
                        break
                    score = dict(
                        citation_correct=False if q.turns[-1].answer_mail_ids else None,
                        unknown=False,
                        answer_correct=False if q.turns[-1].must_contain else None,
                        unknown_correct=False if q.type == "unresolved" else None,
                        seconds=monotonic() - began,
                        calls=calls,
                        unsourced_units=unsourced,
                        research_over_two=int(research > 2),
                        failed=True,
                    )
                    row = dict(id=q.id, type=q.type, turns=turns, error=error_code(exc), score=score)
                if output:
                    row["questions"] = [turn.question for turn in q.turns]
                    output.write(json.dumps(row, ensure_ascii=False) + "\n")
                    output.flush()
            scores.append(score)
            by_type[q.type].append(score)
            progress(dict(done=len(scores), total=len(selected)))
    finally:
        if output:
            output.close()
    return dict(
        started_at=started_at,
        finished_at=now_utc(),
        settings={"sample": sample, "seed": seed},
        **summarize(scores),
        by_type={kind: summarize(values) for kind, values in by_type.items()},
        details=[dict(index=i, **score) for i, score in enumerate(scores)],
    )
