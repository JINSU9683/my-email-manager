"""로컬 평가 세트와 실행 결과. 실행 기록에는 질문·응답·검색 결과를 복제하지 않는다."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from uuid import uuid4

from langchain_core.messages import HumanMessage

from mailmgr.core.llm import DataClass, LlmGateway
from mailmgr.core.ports.search import SearchPort
from mailmgr.core.store import now_utc
from mailmgr.core.store.quote_links import restored_carriers
from mailmgr.features.search.domain.query import (
    all_recall_at_k,
    coverage_at_k,
    metrics,
    recall_at_k,
    thread_candidate_metrics,
    tuning_summary,
)

EVAL_QUESTION_STAGE = "eval_question"


class CandidateError(ValueError):
    """화면에 그대로 보여도 되는 고정 문구(메일·모델 응답을 담지 않음)."""


# 원인이 색인 쪽인지 LLM 쪽인지 화면에서 바로 가를 수 있게 문구 앞에 구분을 붙인다.
NO_INDEXED_MAIL = (
    "색인 문제: 검색 색인까지 끝난 등재 메일이 없습니다."
    " 가져오기가 검색 색인 단계까지 끝난 뒤 다시 시도하세요"
)
LLM_NO_RESPONSE = "LLM 호출 문제: 응답을 받지 못했습니다. 이 단계의 연결·모델·API 키를 확인하세요"
LLM_BAD_FORMAT = "LLM 호출 문제: 응답이 질문 후보 형식(JSON)이 아닙니다. 다시 시도하거나 다른 모델을 고르세요"
LLM_FAILED = "LLM 호출 문제: 호출에 실패했습니다. 이 단계의 연결·모델과 API 키를 확인하세요"


def generate_candidates(
    conn: sqlite3.Connection, gateway: LlmGateway, *, count: int = 20
) -> list[dict[str, Any]]:
    """검색 색인까지 끝난 최근 등재 메일로 후보를 만든다. 사용자가 채택하기 전에는 저장하지 않는다.

    `mail_status.state='indexed'`는 등재 판정일 뿐이라, 색인 전 메일을 정답으로 쓰면
    검색이 찾을 수 없어 recall이 품질과 무관하게 0이 된다.
    """
    mails = conn.execute(
        "SELECT m.id,m.subject,b.new_body_md FROM mail m"
        " JOIN mail_status s ON s.mail_id=m.id JOIN mail_body b ON b.mail_id=m.id"
        " JOIN index_source i ON i.owner_kind='mail' AND i.owner_key=CAST(m.id AS TEXT)"
        " AND i.triage_state='indexed'"
        " WHERE s.state='indexed' AND trim(b.new_body_md)<>''"
        " ORDER BY COALESCE(m.received_at,m.sent_at,m.created_at) DESC,m.id DESC LIMIT ?",
        (min(max(count, 1), 20),),
    ).fetchall()
    if not mails:
        raise CandidateError(NO_INDEXED_MAIL)
    result = gateway.invoke(
        conn,
        EVAL_QUESTION_STAGE,
        [
            HumanMessage(
                json.dumps(
                    [
                        {
                            "mail_id": m["id"],
                            "subject": (m["subject"] or "")[:300],
                            "body": m["new_body_md"][:1200],
                        }
                        for m in mails
                    ],
                    ensure_ascii=False,
                )
            ),
        ],
        DataClass.COMPANY_MAIL,
    )
    if result.status != "done":
        raise CandidateError(LLM_NO_RESPONSE)
    try:
        payload = json.loads(
            result.text.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
        )
    except (ValueError, TypeError) as exc:
        raise CandidateError(LLM_BAD_FORMAT) from exc
    values = payload.get("questions") if isinstance(payload, dict) else None
    if not isinstance(values, list):
        raise CandidateError(LLM_BAD_FORMAT)
    allowed = {m["id"] for m in mails}
    seen: set[int] = set()
    candidates = []
    for value in values[:40]:
        if not isinstance(value, dict):
            continue
        mid, question = value.get("mail_id"), value.get("question")
        if type(mid) is not int or mid not in allowed or mid in seen:
            continue
        if not isinstance(question, str) or not question.strip() or len(question) > 2000:
            continue
        kind = value.get("type", "body")
        if not isinstance(kind, str) or kind not in {"body", "attachment", "person", "period", "english"}:
            kind = "body"
        candidates.append({"question": question.strip(), "answer_mail_ids": [mid], "type": kind})
        seen.add(mid)
    return candidates


def list_questions(conn: sqlite3.Connection, source: str | None = None) -> list[dict[str, Any]]:
    if source not in {None, "sample", "user"}:
        raise ValueError("평가 세트를 확인하세요")
    return [
        {**dict(row), "answer_mail_ids": json.loads(row["answer_mail_ids"]), "enabled": bool(row["enabled"])}
        for row in conn.execute(
            "SELECT * FROM search_eval_question WHERE (? IS NULL OR source=?) ORDER BY id", (source, source)
        )
    ]


def save_question(
    conn: sqlite3.Connection,
    *,
    mail_conn: sqlite3.Connection,
    question: str,
    answer_mail_ids: list[int],
    kind: str,
    enabled: bool = True,
    question_id: str | None = None,
) -> str:
    """사용자가 검수한 질문만 저장한다. 기존 문항의 출처는 유지한다."""
    if not question.strip() or len(question) > 2000 or not kind.strip() or len(kind) > 50:
        raise ValueError("질문과 유형을 확인하세요")
    ids = list(dict.fromkeys(answer_mail_ids))
    if not ids or len(ids) > 100 or any(type(mid) is not int or mid < 1 for mid in ids):
        raise ValueError("정답 메일 번호를 확인하세요")
    for mid in ids:
        if mail_conn.execute("SELECT 1 FROM mail WHERE id=?", (mid,)).fetchone() is None:
            raise ValueError("정답 메일을 찾지 못했습니다")
    if question_id is not None:
        if conn.execute("SELECT 1 FROM search_eval_question WHERE id=?", (question_id,)).fetchone() is None:
            raise KeyError(question_id)
        conn.execute(
            "UPDATE search_eval_question SET question=?,answer_mail_ids=?,type=?,enabled=? WHERE id=?",
            (question.strip(), json.dumps(ids), kind.strip(), int(enabled), question_id),
        )
    else:
        question_id = "user-" + uuid4().hex
        conn.execute(
            "INSERT INTO search_eval_question(id,question,answer_mail_ids,type,source,enabled)"
            " VALUES (?,?,?,?,'user',?)",
            (question_id, question.strip(), json.dumps(ids), kind.strip(), int(enabled)),
        )
    return question_id


def delete_question(conn: sqlite3.Connection, question_id: str) -> None:
    if conn.execute("DELETE FROM search_eval_question WHERE id=?", (question_id,)).rowcount != 1:
        raise KeyError(question_id)


def import_sample_questions(conn: sqlite3.Connection, release: Path, *, mail_conn: sqlite3.Connection) -> int:
    """QA 근거 → ground truth Message-ID → 현재 저장소 번호. 누락은 조용히 버리지 않는다."""
    ground_files = sorted(release.glob("ground_truth_*.json"))
    qa_files = sorted(release.glob("qa_*.json"))
    if len(ground_files) != 1 or not qa_files:
        raise ValueError("샘플 QA와 ground truth가 필요합니다")
    ground = json.loads(ground_files[0].read_text(encoding="utf-8"))
    message_ids = {m["id"]: m["internet_message_id"].strip().casefold() for m in ground["messages"]}
    stored = {
        (r[1] or "").strip().casefold(): int(r[0])
        for r in mail_conn.execute(
            "SELECT id,internet_message_id FROM mail ORDER BY is_restored DESC,id DESC"
        )
        if r[1]
    }
    questions: list[tuple[str, str, str, str]] = []
    for path in qa_files:
        for qa in json.loads(path.read_text(encoding="utf-8")):
            # 이어 묻기 세트는 T9 전용 형식이라 검색 평가 문항으로 가져오지 않는다.
            if qa.get("type") == "followup":
                continue
            answers: list[int] = []
            for evidence in qa["evidence"]:
                message_id = message_ids.get(evidence["message_id"])
                mid = stored.get(message_id or "")
                if mid is None:
                    raise ValueError(f"평가 근거 메일을 찾지 못했습니다: {qa['id']}")
                if mid not in answers:
                    answers.append(mid)
            if not answers:
                raise ValueError(f"평가 정답이 비었습니다: {qa['id']}")
            questions.append((qa["id"], qa["question"], json.dumps(answers), qa["type"]))
    if not questions:
        raise ValueError("샘플 QA와 ground truth가 필요합니다")
    conn.executemany(
        "INSERT INTO search_eval_question(id,question,answer_mail_ids,type,source) VALUES (?,?,?,?,'sample')"
        " ON CONFLICT(id) DO UPDATE SET question=excluded.question,"
        "answer_mail_ids=excluded.answer_mail_ids,type=excluded.type",
        questions,
    )
    return len(questions)


def run_evaluation(
    conn: sqlite3.Connection,
    search: SearchPort,
    *,
    eval_conn: sqlite3.Connection,
    mode: str = "hybrid",
    rewrite: bool = False,
    rerank: bool = False,
    settings: Mapping[str, object] | None = None,
    source: str | None = None,
    questions: Sequence[tuple[str, str, str, Sequence[int]]] | None = None,
) -> dict[str, Any]:
    if mode not in {"keyword", "vector", "hybrid"}:
        raise ValueError("평가 모드를 확인하세요")
    if source not in {None, "sample", "user"}:
        raise ValueError("평가 세트를 확인하세요")
    if questions is None:
        questions = [
            (str(row["id"]), row["type"], row["question"], json.loads(row["answer_mail_ids"]))
            for row in eval_conn.execute(
                "SELECT * FROM search_eval_question WHERE enabled=1 AND (? IS NULL OR source=?) ORDER BY id",
                (source, source),
            )
        ]
    if not questions:
        raise ValueError("평가 세트가 비었습니다")
    started = now_utc()
    rows: list[tuple[str, Sequence[int], Sequence[int]]] = []
    thread_rows: list[tuple[Sequence[int], Sequence[int]]] = []
    spans: list[int] = []
    per_question: dict[str, dict[str, object]] = {}
    members = dict(conn.execute("SELECT mail_id,thread_id FROM thread_member"))
    carriers = restored_carriers(conn)
    thread_aliases: dict[int, set[int]] = {}
    for restored, actual in carriers.items():
        if restored in members:
            thread_aliases.setdefault(members[restored], set()).update(
                members[mid] for mid in actual if mid in members
            )
    times: dict[str, float] = {}
    skipped: dict[str, int] = {}
    for qid, kind, question, answers in questions:
        result = search.search(conn, question, mode=mode, rewrite=rewrite, rerank=rerank)
        ranking = result["mail_ids"]
        rows.append((kind, ranking, answers))
        # 정규화 전의 단독 메일도 서로 같은 스레드로 세지 않는다.
        span = len({("thread", members[mid]) if mid in members else ("mail", mid) for mid in answers})
        spans.append(span)
        thread_rows.append(
            (
                [row["thread_id"] for row in result.get("threads", [])],
                sorted({members[mid] for mid in answers if mid in members}),
            )
        )
        per_question[str(qid)] = {
            "type": kind,
            "hit": bool(recall_at_k(ranking, answers, aliases=carriers)),
            "all": bool(all_recall_at_k(ranking, answers, aliases=carriers)),
            "coverage": coverage_at_k(ranking, answers, aliases=carriers),
            "threads": span,
        }
        for key, value in result["timings"].items():
            times[key] = times.get(key, 0.0) + float(value)
        for stage in result["skipped"]:
            skipped[stage] = skipped.get(stage, 0) + 1
    measured = metrics(rows, spans=spans, aliases=carriers)
    strict = metrics(rows, spans=spans)
    strict.pop("count")
    strict.update(thread_candidate_metrics(thread_rows, spans))
    extra = {key: measured[key] for key in ("all_recall_at_10", "coverage_at_10", "multi", "cross_thread")}
    extra.update(thread_candidate_metrics(thread_rows, spans, aliases=thread_aliases))
    extra.update({f"strict_{key}": value for key, value in strict.items()})
    count = len(rows)
    summary = {
        "mode": mode,
        "rewrite": rewrite,
        "rerank": rerank,
        "source": source,
        "tuning": tuning_summary(),
        **(settings or {}),
    }
    timings: dict[str, Any] = {key: value / count for key, value in times.items()}
    timings["count"] = count
    timings["skipped"] = skipped
    row_id = eval_conn.execute(
        "INSERT INTO search_eval_run(started_at,settings,recall_at_10,mrr,by_type,timings,extra)"
        " VALUES (?,?,?,?,?,?,?)",
        (
            started,
            json.dumps(summary, ensure_ascii=False),
            measured["recall_at_10"],
            measured["mrr"],
            json.dumps(measured["by_type"], ensure_ascii=False),
            json.dumps(timings),
            json.dumps(extra),
        ),
    ).lastrowid
    return {
        "id": row_id,
        "started_at": started,
        "settings": summary,
        **measured,
        **extra,
        "extra": extra,
        "per_question": per_question,
        "timings": timings,
        "citation_accuracy": None,
    }


def recent_results(conn: sqlite3.Connection, limit: int = 10) -> list[dict[str, Any]]:
    return [
        {
            "id": r["id"],
            "started_at": r["started_at"],
            "settings": json.loads(r["settings"]),
            "recall_at_10": r["recall_at_10"],
            "mrr": r["mrr"],
            "by_type": json.loads(r["by_type"]),
            "timings": json.loads(r["timings"]),
            "extra": json.loads(r["extra"]),
            **json.loads(r["extra"]),
            "citation_accuracy": None,
        }
        for r in conn.execute(
            "SELECT * FROM search_eval_run ORDER BY id DESC LIMIT ?", (min(max(1, limit), 100),)
        )
    ]
