"""로컬 평가 세트와 실행 결과. 실행 기록에는 질문·응답·검색 결과를 복제하지 않는다."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from mailmgr.core.ports.search import SearchPort
from mailmgr.core.store import now_utc
from mailmgr.features.search.domain.query import metrics, tuning_summary


def import_sample_questions(conn: sqlite3.Connection, release: Path) -> int:
    """QA 근거 → ground truth Message-ID → 현재 저장소 번호. 누락은 조용히 버리지 않는다."""
    ground_files = sorted(release.glob("ground_truth_*.json"))
    qa_files = sorted(release.glob("qa_*.json"))
    if len(ground_files) != 1 or not qa_files:
        raise ValueError("샘플 QA와 ground truth가 필요합니다")
    ground = json.loads(ground_files[0].read_text(encoding="utf-8"))
    message_ids = {m["id"]: m["internet_message_id"].strip().casefold() for m in ground["messages"]}
    stored = {
        (r[1] or "").strip().casefold(): int(r[0])
        for r in conn.execute("SELECT id,internet_message_id FROM mail ORDER BY is_restored DESC,id DESC")
        if r[1]
    }
    questions: list[tuple[str, str, str, str]] = []
    for path in qa_files:
        for qa in json.loads(path.read_text(encoding="utf-8")):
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
    mode: str = "hybrid",
    rewrite: bool = False,
    rerank: bool = False,
    settings: Mapping[str, object] | None = None,
) -> dict[str, Any]:
    if mode not in {"keyword", "vector", "hybrid"}:
        raise ValueError("평가 모드를 확인하세요")
    questions = conn.execute("SELECT * FROM search_eval_question WHERE enabled=1 ORDER BY id").fetchall()
    if not questions:
        raise ValueError("평가 세트가 비었습니다")
    started = now_utc()
    rows: list[tuple[str, list[int], list[int]]] = []
    times: dict[str, float] = {}
    skipped: dict[str, int] = {}
    for question in questions:
        result = search.search(conn, question["question"], mode=mode, rewrite=rewrite, rerank=rerank)
        rows.append((question["type"], result["mail_ids"], json.loads(question["answer_mail_ids"])))
        for key, value in result["timings"].items():
            times[key] = times.get(key, 0.0) + float(value)
        for stage in result["skipped"]:
            skipped[stage] = skipped.get(stage, 0) + 1
    measured = metrics(rows)
    count = len(rows)
    summary = {
        "mode": mode,
        "rewrite": rewrite,
        "rerank": rerank,
        "tuning": tuning_summary(),
        **(settings or {}),
    }
    timings: dict[str, Any] = {key: value / count for key, value in times.items()}
    timings["count"] = count
    timings["skipped"] = skipped
    row_id = conn.execute(
        "INSERT INTO search_eval_run(started_at,settings,recall_at_10,mrr,by_type,timings)"
        " VALUES (?,?,?,?,?,?)",
        (
            started,
            json.dumps(summary, ensure_ascii=False),
            measured["recall_at_10"],
            measured["mrr"],
            json.dumps(measured["by_type"], ensure_ascii=False),
            json.dumps(timings),
        ),
    ).lastrowid
    return {
        "id": row_id,
        "started_at": started,
        "settings": summary,
        **measured,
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
            "citation_accuracy": None,
        }
        for r in conn.execute(
            "SELECT * FROM search_eval_run ORDER BY id DESC LIMIT ?", (min(max(1, limit), 100),)
        )
    ]
