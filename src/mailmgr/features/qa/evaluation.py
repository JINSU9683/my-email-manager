"""답변 평가. 내용은 명시적 보고서에만 쓰고 집계·진행·저장은 숫자로 제한한다."""

import json
import random
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import nullcontext, suppress
from dataclasses import asdict, dataclass, field
from datetime import datetime
from functools import partial
from pathlib import Path
from statistics import median
from tempfile import NamedTemporaryFile
from threading import Event, Lock
from time import monotonic, sleep
from typing import Any, Literal

from mailmgr.core.evidence import EvidenceAliases, matched_ids
from mailmgr.core.llm.config import swapped_endpoints
from mailmgr.core.llm.gateway import observe_calls, request_tag_scope
from mailmgr.core.store import now_utc
from mailmgr.core.store.quote_links import restored_carriers
from mailmgr.features.qa.adaptive_lanes import AdaptiveLanes
from mailmgr.features.qa.domain.answer import Citation, parse_draft
from mailmgr.features.qa.domain.context import Turn
from mailmgr.features.qa.evaluation_text import judge_json, normalize, strip_citations
from mailmgr.features.qa.events import upgrade_explore_trace
from mailmgr.features.qa.graph import RunResult
from mailmgr.features.qa.ports import TokenUsage
from mailmgr.features.qa.runner import error_code, failure_of, failure_outside, tokens_of, trace_path_of
from mailmgr.features.qa.summary_scoring import (
    ANSWER_KINDS,
    SUMMARY_KINDS,
    SUMMARY_TYPES,
    ForbiddenPoint,
    SummaryJudgement,
    SummaryPoint,
    SummaryRequest,
    SummarySpec,
    SummaryUnit,
    content_lines,
    keyword_lines,
    load_summary_spec,
    parse_forbidden,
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


UnknownCheck = Literal["named", "asserted"]


@dataclass(frozen=True)
class UnknownRequest:
    """모름 정답 문항의 partial 답을 새 규칙으로 판정할 자료. 두 조건을 서로의 자료 없이 따로 묻는다.

    `named`(확인 못 한 값 목록이 묻는 값을 밝혔는가)는 질문과 `not_found`만, `asserted`(답 글이 그 값을
    사실로 단정하는가)는 질문과 출처 링크를 뺀 답 글만 본다.
    """

    check: UnknownCheck
    question: str
    not_found: tuple[str, ...] = ()
    answer: str = ""

    @property
    def prompt_name(self) -> str:
        return f"qa_eval_unknown_{self.check}"

    def prompt_input(self) -> str:
        """판정 모델에 보낼 자료. 질문·목록·답은 지시가 아니라 자료로 넘긴다."""
        value: dict[str, object] = {"question": self.question}
        if self.check == "named":
            value["not_found"] = list(self.not_found)
        else:
            value["answer"] = strip_citations(self.answer)
        return json.dumps(value, ensure_ascii=False)


UnknownJudge = Callable[[UnknownRequest], JudgeValue[bool]]


def parse_unknown_judgement(text: str, check: UnknownCheck) -> bool:
    """모름 판정 응답 `{"<check>": 참거짓}`을 읽는다. 형식이 틀리면 ValueError다."""
    value = judge_json(text)
    if not isinstance(value, dict) or not isinstance(value.get(check), bool):
        raise ValueError("invalid_unknown_judgement")
    return bool(value[check])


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
    unknown_primary: UnknownJudge | None = None
    """모름 정답 문항의 partial 답 판정(2026-12-14). 사실 판정과 같은 단계·`mode`를 쓴다."""
    unknown_backup: UnknownJudge | None = None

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

    def unknown(self, request: UnknownRequest) -> tuple[bool, JudgeAttribution]:
        primary, backup = self.judges.unknown_primary, self.judges.unknown_backup
        if primary is None:
            raise ValueError("unknown_judge_unavailable")
        return self.run(
            partial(primary, request),
            partial(backup, request) if backup is not None else None,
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
    answer_kind: str | None = None
    forbidden: tuple[ForbiddenPoint, ...] = ()
    """사실 문항의 금지 값. 요점·목록·표 문항의 금지 항목은 `summary`에 있다."""
    summary: SummarySpec | None = None
    evidence_aliases: EvidenceAliases | None = field(default=None, compare=False, repr=False)


@dataclass(frozen=True)
class Question:
    id: str
    type: str
    turns: tuple[QuestionTurn, ...]
    summary: SummarySpec | None = None
    needs: tuple[str, ...] = ()

    @property
    def per_turn(self) -> bool:
        """v1.2 이어 묻기: 턴마다 채점하고 모두 맞아야 맞음. v1의 2턴 대화는 마지막 턴만 본다."""
        return len(self.turns) > 1 and all(turn.answer_kind for turn in self.turns)


def _read_json_lines(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _people(folder: Path) -> dict[str, str]:
    """`people.json`의 인물 id → 동명이인을 가릴 수 있는 한 줄(이름·표시 이름·부서·주소)."""
    path = folder / "people.json"
    if not path.exists():
        return {}
    lines = {}
    for person in json.loads(path.read_text(encoding="utf-8"))["people"]:
        parts = [
            "·".join(person.get("names", ())),
            "·".join(person.get("display_names", ())),
            person.get("dept") or "",
            "·".join(person.get("addresses", ())),
        ]
        lines[person["id"]] = " / ".join(part for part in parts if part)
    return lines


def load_qa_file(path: Path, conn: sqlite3.Connection, *, at: str = "final") -> list[Question]:
    """배포본의 합성 ID는 옆 messages.jsonl의 Message-ID를 거쳐 현재 DB 번호로 푼다.

    `at`은 시점 짝 문항에서 읽을 쪽(`base`·`final`)이다.
    """
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise QaFileError("평가 문항 파일과 근거 메일을 확인하세요") from None
    return load_qa_payload(payload, path.parent, conn, at=at)


def load_qa_payload(
    payload: Any, folder: Path, conn: sqlite3.Connection, *, at: str = "final"
) -> list[Question]:
    """문항 파일 내용(목록)을 읽는다. 합성 메일 ID는 `folder`의 messages.jsonl로 푼다."""
    current = ""
    try:
        messages = {m["id"]: m for m in _read_json_lines(folder / "messages.jsonl")}
        message_ids = {key: m["internet_message_id"].strip().casefold() for key, m in messages.items()}
        stored = {
            (r[1] or "").strip().casefold(): int(r[0])
            for r in conn.execute("SELECT id,internet_message_id FROM mail ORDER BY is_restored DESC,id DESC")
            if r[1]
        }
        people = _people(folder)
        aliases = restored_carriers(conn)

        def resolve_mail(message_id: str) -> int:
            try:
                return stored[message_ids.get(message_id, message_id).strip().casefold()]
            except KeyError:
                raise _QaFileError(f"{current}: 근거 메일 {message_id}을(를) 메일함에서 찾지 못함") from None

        def mail_line(message_id: str) -> str:
            mail = messages[message_id]
            sender = (mail.get("from") or {}).get("name", "")
            date = str(mail.get("sent_at", ""))[:10]
            return f"제목 {mail.get('subject', '')} · 보낸 사람 {sender} · 날짜 {date}"

        def list_spec(raw: dict[str, Any], kind: str) -> SummarySpec:
            """목록 문항: 정답 하나가 요점 하나, 넣으면 틀린 메일·사람이 금지 항목이다."""
            forbidden = list(parse_forbidden(raw.get("forbidden", [])))
            if kind == "mail_list":
                points = [
                    SummaryPoint(
                        f"이 메일을 답에 담음: {mail_line(entry['message_id'])}",
                        True,
                        (),
                        (resolve_mail(entry["message_id"]),),
                    )
                    for entry in raw["expected_mails"]
                ]
                forbidden += [
                    ForbiddenPoint(f"이 메일을 조건에 맞다고 담음: {mail_line(mid)}", "out_of_scope")
                    for mid in raw.get("forbidden_mails", [])
                ]
            else:
                points = [
                    SummaryPoint(f"이 사람을 답으로 듦: {people[pid]}", True, (), ())
                    for pid in raw["expected_people"]
                ]
                forbidden += [
                    ForbiddenPoint(f"이 사람을 답으로 듦: {people[pid]}", "wrong_person")
                    for pid in raw.get("forbidden_people", [])
                ]
            if not points:
                raise ValueError
            return SummarySpec(tuple(points), tuple(forbidden), kind)

        def load_turn(raw: dict[str, Any], qtype: str) -> QuestionTurn:
            question = raw["question"]
            must = raw.get("must_contain")
            if not isinstance(question, str) or not 1 <= len(question.strip()) <= 2000:
                raise ValueError
            if must is not None and (
                not isinstance(must, list)
                or not all(type(s) in (str, int, float) and str(s).strip() for s in must)
            ):
                raise ValueError
            kind = raw.get("answer_kind")
            if kind is not None and kind not in ANSWER_KINDS:
                raise ValueError
            summary = None
            if kind in ("mail_list", "people_list"):
                summary = list_spec(raw, kind)
            elif kind in SUMMARY_KINDS:
                summary = load_summary_spec(raw, resolve_mail, kind)
            elif kind is None and qtype in SUMMARY_TYPES:
                summary = load_summary_spec({**raw, "type": qtype}, resolve_mail)
            answers = [resolve_mail(e["message_id"]) for e in raw.get("evidence", [])]
            # 시점 짝 문항은 그 시점에 "확인 못 함"이 정답이면 근거가 없고 정답 글자로 채점한다.
            if not answers and qtype not in NO_EVIDENCE_TYPES and not (qtype == "timepoint" and must):
                raise ValueError
            return QuestionTurn(
                question,
                tuple(dict.fromkeys(answers)),
                tuple(str(s) for s in must) if must and summary is None else None,
                raw.get("answer"),
                kind,
                parse_forbidden(raw.get("forbidden", [])) if kind == "fact" else (),
                summary,
                aliases,
            )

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
            if kind == "timepoint":
                raw_turns = [{**value["at"][at], "question": value["question"]}]
            elif kind == "followup":
                raw_turns = value["turns"]
            else:
                raw_turns = [value]
            if not isinstance(raw_turns, list) or not raw_turns:
                raise ValueError
            v1_followup = kind == "followup" and not all("answer_kind" in raw for raw in raw_turns)
            if v1_followup and len(raw_turns) != 2:
                raise ValueError
            turns = tuple(load_turn(raw, kind) for raw in raw_turns)
            questions.append(Question(qid, kind, turns, turns[-1].summary, tuple(value.get("needs", ()))))
        return questions
    except _QaFileError as exc:
        raise QaFileError(f"평가 문항 파일과 근거 메일을 확인하세요 ({exc})") from None
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        where = f" ({current} 형식 오류)" if current else ""
        raise QaFileError(f"평가 문항 파일과 근거 메일을 확인하세요{where}") from None


def reference_now(qa_files: Sequence[Path], *, at: str = "final") -> datetime | None:
    """문항이 "오늘"로 삼는 시각. 시점 짝 문항의 해당 쪽 값, 없으면 옆 `manifest.json`의 값.

    파일마다 다르면 거부한다. 어디에도 없으면 `None`(PC 시각).
    """
    found: set[str] = set()
    for path in qa_files:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            sides = {
                value["at"][at]["reference_now"]
                for value in payload
                if isinstance(value, dict) and "reference_now" in value.get("at", {}).get(at, {})
            }
            manifest = path.parent / "manifest.json"
            if sides:
                found |= sides
            elif manifest.exists():
                value = json.loads(manifest.read_text(encoding="utf-8")).get("reference_now")
                if value:
                    found.add(value)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            raise QaFileError("평가 문항 파일의 기준 시각을 읽지 못했습니다") from None
    if len(found) > 1:
        values = ", ".join(sorted(found))
        raise QaFileError(f"문항 파일마다 기준 시각이 다릅니다({values}). --today를 지정하세요")
    return datetime.fromisoformat(found.pop()) if found else None


class _QaFileError(Exception):
    """문항 파일 안에서 어느 문항이 왜 실리지 않는지 담는다."""


class QaFileError(ValueError):
    """문항 파일을 실을 수 없다. 메시지는 문항 번호·합성 메일 번호만 담는다(경로·메일 내용 없음)."""


def load_questions(
    conn: sqlite3.Connection,
    qa_files: Sequence[Path] = (),
    followups: Path | None = None,
    *,
    at: str = "final",
    eval_conn: sqlite3.Connection | None = None,
) -> list[Question]:
    if qa_files:
        questions = [q for path in qa_files for q in load_qa_file(path, conn, at=at)]
    elif eval_conn is not None:
        aliases = restored_carriers(conn)
        questions = [
            Question(
                str(r["id"]),
                r["type"],
                (
                    QuestionTurn(
                        r["question"], tuple(json.loads(r["answer_mail_ids"])), evidence_aliases=aliases
                    ),
                ),
            )
            for r in eval_conn.execute("SELECT * FROM search_eval_question WHERE enabled=1 ORDER BY id")
        ]
    else:
        raise ValueError("평가 문항 파일이나 평가 저장소가 필요합니다")
    if followups:
        questions.extend(load_qa_file(followups, conn, at=at))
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
            direct = tuple(unit.get("direct_ids", ()))
            restored.append(SummaryUnit(n, unit["text"], tuple(unit["mail_ids"]), direct))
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


def _graded_units(spec: SummarySpec | None, row: Mapping[str, Any]) -> list[SummaryUnit]:
    """채점할 사실 단위. 표 문항은 "확인 못 함" 목록도 단위로 붙인다."""
    units = _report_units(row)
    if spec is not None and spec.mode == "table" and "summary_units" not in row and row.get("turns"):
        for entry in row["turns"][-1].get("not_found", ()):
            units.append(SummaryUnit(len(units) + 1, f"확인 못 함: {entry}", ()))
    return units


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
    score.update(
        judged_correct=None,
        answer_correct=None,
        citation_correct=None,
        strict_citation_correct=None,
        judge_failed=False,
    )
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


def _check_forbidden(q: Question, row: dict[str, Any], run: _Fallback) -> None:
    """사실 문항의 금지 값을 지금 사실로 단정했는지 따로 판정한다. 단정하면 틀림이다."""
    score, turn = row["score"], q.turns[-1]
    units = _report_units(row)
    if score.get("failed") or not units:
        return
    try:
        verdict, attribution = run.summary(SummaryRequest(turn.question, {}, turn.forbidden, tuple(units)))
    except Exception:
        score["judge_failed"] = True
        if turn.must_contain:
            score["judged_correct"] = None
        return
    score["forbidden_asserted"] = sum(verdict.forbidden.values())
    if score["forbidden_asserted"] and score["judged_correct"]:
        score["judged_correct"] = False
    if "judge_by" not in score:
        attribution.record(score)


def _grade(q: Question, row: dict[str, Any], run: _Fallback | None) -> None:
    """답 하나(`row["turns"][-1]`)를 그 문항의 답 모양으로 채점해 `row["score"]`에 쓴다."""
    score = row["score"]
    if q.summary is not None:
        _score_summary(q, q.summary, row, _graded_units(q.summary, row), run)
        return
    answer = row["turns"][-1]["answer_md"] if row.get("turns") else ""
    score["judged_correct"], score["judge_failed"], attribution = _judged(
        q, answer, score["answer_correct"], run.fact if run else None
    )
    score.pop("judge_by", None)
    score.pop("judge_endpoint", None)
    if attribution is not None:
        attribution.record(score)
    score.pop("judge_pending", None)
    if q.turns[-1].forbidden and run is not None:
        _check_forbidden(q, row, run)
    pending_unknown = score.get("unknown_correct") is not None and score.get("unknown_correct_v2") is None
    if pending_unknown and run is not None:
        _judge_unknown(q, row, run)


def _unknown_rule(outcome: object, not_found: Sequence[object]) -> bool | None:
    """모름 정답 문항의 새 규칙(2026-12-14) 중 채점 모델 없이 정해지는 값.

    partial은 채점 모델에 물어야 해서 None이다.
    """
    if outcome == "unknown":
        return True
    if outcome == "partial" and not_found:
        return None
    return False


def _judge_unknown(q: Question, row: dict[str, Any], run: _Fallback) -> None:
    """partial 답이 묻는 값을 확인 못 함으로 밝혔고(named) 그 값을 단정하지 않았는지(asserted) 따로 묻는다."""
    score, turn = row["score"], row["turns"][-1]
    for key in ("unknown_named", "unknown_asserted"):
        score.pop(key, None)
    question = str(turn.get("question") or q.turns[-1].question)
    requests = (
        UnknownRequest("named", question, not_found=tuple(str(e) for e in turn.get("not_found") or ())),
        UnknownRequest("asserted", question, answer=strip_citations(str(turn.get("answer_md") or ""))),
    )
    verdicts: dict[str, bool] = {}
    for request in requests:
        try:
            verdicts[request.check], attribution = run.unknown(request)
        except Exception:
            score.update(unknown_correct_v2=None, judge_failed=True)
            return
        if "judge_by" not in score:
            attribution.record(score)
    score.update(
        unknown_named=verdicts["named"],
        unknown_asserted=verdicts["asserted"],
        unknown_correct_v2=verdicts["named"] and not verdicts["asserted"],
    )


def _grade_turns(q: Question, row: dict[str, Any], run: _Fallback | None) -> None:
    """턴마다 채점한다. 모두 맞으면 맞음, 하나라도 틀리면 틀림, 그 밖은 판정 없음이다."""
    score = row["score"]
    results: list[dict[str, Any]] = []
    for turn, payload in zip(q.turns, row["turns"], strict=False):
        sub = Question(q.id, q.type, (turn,), turn.summary)
        part: dict[str, Any] = {"turns": [payload], "score": _answer_score(sub, payload)}
        _grade(sub, part, run)
        verdict = part["score"]
        results.append(dict(verdict, correct=question_correct(verdict)))
    correct = [r["correct"] for r in results] + [None] * (len(q.turns) - len(results))
    score["judged_correct"] = (
        False if False in correct or score.get("failed") else None if None in correct else True
    )
    score["judge_failed"] = any(r.get("judge_failed") for r in results)
    score["turns_graded"] = True
    score.pop("judge_pending", None)
    row["turn_scores"] = results


def _expects_unknown(q: Question) -> bool:
    return not q.turns[-1].answer_mail_ids and q.type != "timepoint"


def _answer_score(q: Question, payload: Mapping[str, Any]) -> dict[str, Any]:
    """답 글·인용·결과 종류만으로 정해지는 점수."""
    expected = q.turns[-1]
    cited: set[int] = set()
    for c in payload.get("citations", ()):
        if c["kind"] == "mail" and c.get("mail_id") is not None:
            cited.add(c["mail_id"])
        elif c["kind"] == "query":
            cited.update(c.get("mail_ids", ()))
    unknown = payload.get("outcome") == "unknown"
    expects_unknown = _expects_unknown(q)
    answer = payload.get("answer_md", "")
    gold = set(expected.answer_mail_ids)
    return dict(
        citation_correct=bool(matched_ids(cited, gold, expected.evidence_aliases)) if gold else None,
        strict_citation_correct=bool(gold & cited) if gold else None,
        unknown=unknown,
        answer_correct=all(normalize(s) in normalize(answer) for s in expected.must_contain)
        if expected.must_contain
        else None,
        unknown_correct=unknown if expects_unknown else None,
        unknown_correct_v2=_unknown_rule(payload.get("outcome"), payload.get("not_found") or ())
        if expects_unknown
        else None,
        judged_correct=None,
        judge_failed=False,
        failed=False,
    )


def _token_score(tokens: TokenUsage) -> dict[str, int]:
    return dict(
        input_tokens=tokens.input, cached_input_tokens=tokens.cached_input, output_tokens=tokens.output
    )


def _score(
    q: Question,
    payload: Mapping[str, Any],
    seconds: float,
    calls: int,
    unsourced: int,
    tokens: TokenUsage,
) -> dict[str, Any]:
    score = _answer_score(q, payload)
    del score["judged_correct"], score["judge_failed"]
    if q.per_turn:
        # 턴마다 채점하므로 마지막 턴의 문자열 일치·모름 지표는 문항 점수로 쓰지 않는다.
        score.update(answer_correct=None, unknown_correct=None, unknown_correct_v2=None)
    return dict(
        score,
        seconds=seconds,
        calls=calls,
        unsourced_units=unsourced,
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
        and (s.get("answer_correct") is not None or s.get("turns_graded"))
        and s.get("unknown_correct") is None
    ]
    return dict(
        questions=len(scores),
        citation_accuracy=ratio("citation_correct"),
        strict_citation_accuracy=ratio("strict_citation_correct"),
        unknown_rate=ratio("unknown"),
        answer_accuracy=ratio("answer_correct"),
        judged_accuracy=ratio("judged_correct"),
        judged_questions=len(judged),
        judged_correct=sum(s.get("judged_correct") is True for s in judged),
        # 정답 문자열도 요약 정답도 없고 근거가 있어 "모름" 채점도 아닌 문항(v1.2 요점·목록 답 모양 등).
        unscored=sum(
            "summary_passed" not in s
            and not s.get("failed")
            and not s.get("turns_graded")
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
        # 모름 정확: 옛 규칙(unknown만 맞음)과 새 규칙(_v2, 2026-12-14)을 함께 낸다.
        unknown_accuracy=ratio("unknown_correct"),
        unknown_questions=sum(s.get("unknown_correct") is not None for s in scores),
        unknown_correct=sum(s.get("unknown_correct") is True for s in scores),
        unknown_accuracy_v2=ratio("unknown_correct_v2"),
        unknown_correct_v2=sum(s.get("unknown_correct_v2") is True for s in scores),
        avg_seconds=sum(s["seconds"] for s in scores) / len(scores) if scores else 0,
        max_seconds=max((s["seconds"] for s in scores), default=0),
        avg_calls=sum(s["calls"] for s in scores) / len(scores) if scores else 0,
        max_calls=max((s["calls"] for s in scores), default=0),
        sh_calls=sum(s.get("sh_calls", 0) for s in scores),
        grep_calls=sum(s.get("grep_calls", 0) for s in scores),
        unsourced_units=sum(s["unsourced_units"] for s in scores),
        failed=sum(s["failed"] for s in scores),
        # 토큰 기록 이전의 보고서·저장 결과는 0으로 본다.
        input_tokens=sum(s.get("input_tokens", 0) for s in scores),
        cached_input_tokens=sum(s.get("cached_input_tokens", 0) for s in scores),
        output_tokens=sum(s.get("output_tokens", 0) for s in scores),
    )


def question_correct(score: Mapping[str, Any], *, old_unknown_rule: bool = False) -> bool | None:
    """문항 하나가 맞았는지: 모름 정확 → 판정 정확 → 요약 통과 순으로 처음 정해진 값.

    모름 정확은 새 규칙(`unknown_correct_v2`)이 있으면 그것, 없으면(새 규칙 전 보고서) 옛 규칙이다.
    `old_unknown_rule`이면 늘 옛 규칙(`unknown_correct`)을 쓴다. 셋 다 없으면(판정 실패, 요약 미채점)
    판정 없음(`None`)이다.
    """
    new_rule = not old_unknown_rule and "unknown_correct_v2" in score
    unknown = "unknown_correct_v2" if new_rule else "unknown_correct"
    for key in (unknown, "judged_correct", "summary_passed"):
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
                        **{k: score[k] for k in ("unknown_correct_v2",) if k in score},
                    )
                )
                is True
            )
            if "summary_passed" in score:
                counts["summary_passed"] = counts.get("summary_passed", 0) + int(
                    score.get("summary_passed") is True
                )
    by_type = {}
    for kind in sorted({q["type"] for q in per_question.values()}):
        groups = [{qid: s for qid, s in run.items() if s["type"] == kind} for run in outcomes]
        summary_ids = {qid for group in groups for qid, s in group.items() if "summary_passed" in s}
        summary = bool(summary_ids)
        mixed = summary and summary_ids != {qid for group in groups for qid in group}
        unknown_ids = {
            qid for group in groups for qid, s in group.items() if s.get("unknown_correct") is not None
        }
        judged_ids = (
            {
                qid
                for group in groups
                for qid, s in group.items()
                if s["answer"] is not None or s.get("turns_graded")
            }
            - summary_ids
            - unknown_ids
        )
        by_type[kind] = {
            "count": sum(q["type"] == kind for q in per_question.values()),
            "judged_questions": len(judged_ids),
            "unknown_questions": len(unknown_ids),
            "unknown_correct": stats(
                [sum(s.get("unknown_correct") is True for s in group.values()) for group in groups]
            ),
            "unknown_correct_v2": stats(
                [sum(s.get("unknown_correct_v2") is True for s in group.values()) for group in groups]
            ),
        }
        if summary:
            by_type[kind]["summary_passed"] = stats(
                [sum(s.get("summary_passed") is True for s in group.values()) for group in groups]
            )
        if mixed or not summary:
            by_type[kind]["judged_correct"] = stats(
                [
                    sum(qid in judged_ids and s["judged"] is True for qid, s in group.items())
                    for group in groups
                ]
            )
    if any("summary_passed" in values for values in by_type.values()):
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
        strict_citation_correct=stats(
            [sum(s.get("strict_cited") is True for s in run.values()) for run in outcomes]
        )
        if any("strict_cited" in s for run in outcomes for s in run.values())
        else None,
        **summary_totals,
        **{
            key: sum(r.get(key, 0) for r in results)
            for key in (
                "judge_failed",
                "judge_backup",
                "unsourced_units",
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
    """연결 이름은 실제 실행 칸 수만큼 반복한다.

    자동 칸이면 최대 칸 수만큼 반복하고 adaptive가 동시에 도는 문항 수를 정한다.
    """

    endpoints: tuple[str, ...]
    source: str
    stages: frozenset[str]
    adaptive: AdaptiveLanes | None = None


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
        if q.turns[-1].answer_kind:
            row["answer_kind"] = q.turns[-1].answer_kind
        if q.needs:
            row["needs"] = list(q.needs)
        # 다시 채점이 문항 파일 없이 정답 핵심 문자열을 읽는다.
        if q.turns[-1].must_contain:
            row["must_contain"] = list(q.turns[-1].must_contain)

    return collect_answers(
        selected,
        lambda q, stopping: answer_question(q, run_once, stopping),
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

    adaptive = lanes.adaptive if lanes is not None else None

    def drain(endpoint: str | None) -> None:
        while True:
            # 자동 칸: 돌고 있는 문항이 지금 칸 수보다 적을 때만 새 문항을 가져간다(돌던 문항은 끊지 않는다).
            if adaptive is not None and not adaptive.acquire(stopping):
                return
            try:
                if not take(endpoint):
                    return
            finally:
                if adaptive is not None:
                    adaptive.release()

    def take(endpoint: str | None) -> bool:
        """문항 하나를 맡아 끝낸다. 더 맡을 문항이 없거나 멈춰야 하면 False."""
        nonlocal done, report_upgraded
        with guard:
            if stopping():
                return False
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
                    return False
                speed.start(endpoint)
            q = next(pending, None)
            if q is None:
                return False
            restored = rows.get(q.id)
        if restored is not None:
            row = restored
            upgraded = restore(q, row)
        else:
            if adaptive is not None:
                adaptive.started()
            # 꼬리표를 켠 연결이면 요청마다 `<보고서 이름>-<문항>-a<순번>`을 붙인다(프록시 기록과 맞추기용).
            with request_tag_scope(f"{report.stem if report is not None else 'eval'}-{q.id}"):
                result = answer(q, stopping)
            if result is None:
                return False
            row = result
            if endpoint is not None:
                row["endpoint"] = endpoint
            upgraded = False
        with guard:
            if stopping():
                return False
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
        return True

    output = report.open("a" if resume else "w", encoding="utf-8") if report else None
    try:
        if len(endpoints) > 1:
            with (
                observe_calls(adaptive.observe) if adaptive is not None else nullcontext(),
                ThreadPoolExecutor(max_workers=len(endpoints), thread_name_prefix="qa-answer") as pool,
            ):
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


def answer_question(
    q: Question,
    run_once: Callable[[str, Sequence[Turn]], RunResult],
    stopped: Callable[[], bool],
    *,
    history: list[Turn] | None = None,
    after_turn: Callable[[int], None] = lambda _: None,
) -> dict[str, Any] | None:
    """`history`를 주면 그 대화에 이어 쓴다(압축 실험이 설정을 덮어쓴 대화). `after_turn(턴 번호)`는
    턴을 마칠 때마다 부른다(수동 압축 위치)."""
    from mailmgr.features.qa.transcript import EvaluationHistory

    if history is None:
        history = EvaluationHistory()
    turns = []
    began = monotonic()
    calls = unsourced = 0
    tokens = TokenUsage()
    try:
        for index, turn in enumerate(q.turns):
            if stopped():
                return None
            turn_started = monotonic()
            try:
                # 실패만 남기는 상세 기록(MAILMGR_QA_TRACE=failed)의 파일 이름. 실패 줄에 경로가 남는다.
                with suppress(AttributeError):
                    history.trace_key = f"{q.id}-t{index + 1}"  # type: ignore[attr-defined]
                result = run_once(turn.question, history)
            except Exception as exc:
                tokens += tokens_of(exc)
                raise
            tokens += result.tokens
            calls += result.llm_calls
            # 조립된 링크를 parser의 장부 표기로 되돌려 최종 사실 단위를 검사한다.
            answer_md = result.answer.answer_md
            if q.turns[index].summary is not None or q.summary is not None:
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
            after_turn(index + 1)
        if stopped():
            return None
        score = _score(q, turns[-1], monotonic() - began, calls, unsourced, tokens)
        row = dict(id=q.id, type=q.type, turns=turns, score=score)
        judged = True
    except Exception as exc:
        if stopped():
            return None
        score = dict(
            citation_correct=False if q.turns[-1].answer_mail_ids else None,
            strict_citation_correct=False if q.turns[-1].answer_mail_ids else None,
            unknown=False,
            answer_correct=False if q.turns[-1].must_contain else None,
            judged_correct=False if q.turns[-1].must_contain else None,
            judge_failed=False,
            unknown_correct=False if _expects_unknown(q) else None,
            unknown_correct_v2=False if _expects_unknown(q) and not q.per_turn else None,
            seconds=monotonic() - began,
            calls=calls,
            unsourced_units=unsourced,
            failed=True,
            **_token_score(tokens),
        )
        row = dict(id=q.id, type=q.type, turns=turns, error=error_code(exc), score=score)
        # 러너가 원인을 붙이지 못한 예외(평가 후처리 등)도 종류·위치를 남긴다.
        row["failure"] = failure if (failure := failure_of(exc)) is not None else failure_outside(exc)
        if (path := trace_path_of(exc)) is not None:
            row["trace"] = path
        judged = False
    if q.per_turn:
        score["judge_failed"] = False
        if judged:
            score.update(judged_correct=None, judge_pending=True)
        else:
            score.update(judged_correct=False, turns_graded=True)
    elif q.summary is not None:
        units = _graded_units(q.summary, row) if judged else []
        _score_summary(q, q.summary, row, units, defer=True)
    elif judged:
        # 판정 시간은 문항 시간에 넣지 않는다(답변 속도 지표와 섞지 않음).
        score["judged_correct"], score["judge_failed"], _ = _judged(
            q, turns[-1]["answer_md"], score["answer_correct"], None
        )
        answered = bool(strip_citations(turns[-1]["answer_md"]))
        undecided = bool(q.turns[-1].must_contain) and score["judged_correct"] is None
        if answered and (undecided or q.turns[-1].forbidden):
            score["judge_pending"] = True
        if score.get("unknown_correct") is not None and score.get("unknown_correct_v2") is None:
            score["judge_pending"] = True  # 모름 정답 문항의 partial 답(새 규칙)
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
        row = {**original, "score": dict(original["score"])}
        if q.per_turn:
            _grade_turns(q, row, run)
        else:
            _grade(q, row, run)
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
        if "unknown_correct_v2" in score:
            outcomes[q.id]["unknown_correct_v2"] = score["unknown_correct_v2"]
        if "strict_citation_correct" in score:
            outcomes[q.id]["strict_cited"] = score["strict_citation_correct"]
        if "summary_passed" in score:
            outcomes[q.id]["summary_passed"] = score["summary_passed"]
        if score.get("turns_graded"):
            outcomes[q.id]["turns_graded"] = True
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


def _reset_unknown_rule(row: dict[str, Any]) -> None:
    """모름 정답 문항 줄(`unknown_correct`가 있음)의 새 규칙 값을 결과로 다시 정한다.

    partial은 판정 대기로 둔다.
    """
    score = row["score"]
    if score.get("unknown_correct") is None or row.get("turn_scores"):
        return
    for key in ("unknown_named", "unknown_asserted"):
        score.pop(key, None)
    turn = row["turns"][-1] if row.get("turns") else {}
    rule = False if score.get("failed") else _unknown_rule(turn.get("outcome"), turn.get("not_found") or ())
    score["unknown_correct_v2"] = rule
    if rule is None:
        score.update(judge_failed=False, judge_pending=True)
        score.pop("judge_by", None)
        score.pop("judge_endpoint", None)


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
        _reset_unknown_rule(row)
        loaded = known.get(row["id"])
        graded_by_file = loaded is not None and (loaded.per_turn or bool(loaded.turns[-1].forbidden))
        if row.get("turn_scores") or graded_by_file:
            if loaded is None:
                raise ValueError("이어 묻기의 다시 채점에는 해당 --qa-file·--followups 문항이 필요합니다")
            asked = [t.get("question") for t in row.get("turns") or ()]
            if asked != [t.question for t in loaded.turns[: len(asked)]]:
                raise ValueError("평가 보고서의 문항이 현재 세트와 다릅니다")
            if asked and not row["score"].get("failed"):
                row["score"].update(judged_correct=None, judge_failed=False, judge_pending=True)
            selected.append(loaded)
            continue
        if row["type"] in SUMMARY_TYPES or row.get("answer_kind") in SUMMARY_KINDS:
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
            units = _graded_units(summary_question.summary, row)
            _score_summary(summary_question, summary_question.summary, row, units, defer=True)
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
