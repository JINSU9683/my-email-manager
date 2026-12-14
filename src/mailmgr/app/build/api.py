"""초기 구축 API. DB를 쓰는 엔드포인트는 연결을 만든 이벤트 루프 스레드에서 실행한다."""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import threading
import time
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager, closing
from dataclasses import dataclass
from datetime import date as LocalDate
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, Protocol, TypeVar
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel, Field, SecretStr, model_validator

from mailmgr.app.assembly import gateway, notify_decisions, office_enabled
from mailmgr.app.build.cache import DEFAULT_SUMMARY_CACHE_TTL, DataVersionProbe, StaleCache, SummaryCache
from mailmgr.app.build.dialogs import browse_pst
from mailmgr.app.build.env import inspect_environment
from mailmgr.app.build.estimate import speeds, stored_days
from mailmgr.app.build.eta import LiveRate, ready_seconds, wave_shares
from mailmgr.app.build.models import ModelDownloads, cached_model, candidates, validate_model
from mailmgr.app.build.runs import log_run
from mailmgr.app.build.scan import SCAN_KEY, ScanRunner
from mailmgr.app.build.scheduler import TaskScheduler
from mailmgr.app.build.sources import add_outlook, add_psts, outlook_folders
from mailmgr.app.build.waves import pending_pipeline_count
from mailmgr.app.build.worker import PIPELINE, WAVE_PIPELINE, WAVE_SIZES, BuildWorker, enqueue
from mailmgr.app.config import Settings
from mailmgr.app.config_export import SETTING_KEYS
from mailmgr.app.gpu import REQUIRED_PREFIX, required_gb
from mailmgr.app.interpretation import PARALLEL_KEY, WINDOW_KEY, backlog, load_parallel, load_schedule
from mailmgr.app.llm_trials import Trials
from mailmgr.core.config import ConfigStore
from mailmgr.core.config.models import MAX_LANES
from mailmgr.core.config.profile import load_profile
from mailmgr.core.config.start_date import load_cutoff, load_start_date, save_start_date
from mailmgr.core.file_skip import (
    SKIP_SETTING,
    SkipRule,
    extension_counts,
    normalize_extensions,
    skip_rule,
)
from mailmgr.core.jobs.gpu import GpuUser
from mailmgr.core.jobs.wait import rate_waits
from mailmgr.core.llm import (
    Endpoint,
    EndpointKind,
    LlmGateway,
    MemoryCredentialStore,
    WindowsCredentialStore,
    add_model,
    load_endpoint,
    save_endpoint,
)
from mailmgr.core.llm.config import delete_endpoint, list_endpoints, list_stages
from mailmgr.core.store import Store, now_utc
from mailmgr.features.attachments.adapters.office_com import installed as office_installed
from mailmgr.features.attachments.office import OFFICE_SETTING
from mailmgr.features.ingestion.com_job import COM_CAPTURE
from mailmgr.features.ingestion.first_batch import FIRST_BATCH
from mailmgr.features.ingestion.pst_job import PST_CAPTURE
from mailmgr.features.ingestion.sources import unregister_source
from mailmgr.features.interpretation.domain.window import InterpretationWindow
from mailmgr.features.interpretation.recent import RECENT
from mailmgr.features.interpretation.service import FILES, MAILS
from mailmgr.features.interpretation.thread_cards import CARDS

T = TypeVar("T")
PendingCounter = Callable[[Sequence[int] | None, str | None], int]


class ReadStore(Protocol):
    """조회 함수가 공통으로 쓰는 최소 읽기 저장소 모양(Store와 요청 스레드 읽기 연결 둘 다 만족)."""

    @property
    def writer(self) -> sqlite3.Connection: ...

    @property
    def config(self) -> ConfigStore: ...

    @property
    def data_dir(self) -> Path: ...


@dataclass(frozen=True)
class _ReadOnlyStore:
    """요청 스레드에서 연 읽기 전용 연결을 기존 조회 함수에 넘기는 얇은 묶음."""

    writer: sqlite3.Connection
    config: ConfigStore
    data_dir: Path


def _read_snapshot[R](data_dir: Path, config: ConfigStore, action: Callable[[_ReadOnlyStore], R]) -> R:
    """요청 스레드에서 새 읽기 전용 연결을 열고 BEGIN 스냅샷으로 읽은 뒤 같은 스레드에서 닫는다."""
    store = Store(data_dir, config=config)
    try:
        with closing(store.reader()) as conn:
            conn.execute("BEGIN")
            try:
                return action(_ReadOnlyStore(writer=conn, config=config, data_dir=data_dir))
            finally:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
    finally:
        store.close()


def _build_stamp(
    conn: sqlite3.Connection,
) -> tuple[tuple[tuple[int, str], ...], tuple[int, str] | None]:
    """진행 중 빌드의 (id, state) 묶음과 최신 빌드 상태. 바뀌면 집계 캐시를 바로 비운다."""
    active = tuple(
        (int(row[0]), str(row[1]))
        for row in conn.execute(
            "SELECT id, state FROM build WHERE state IN ('running','queued','paused') ORDER BY id"
        )
    )
    latest_row = conn.execute("SELECT id, state FROM build ORDER BY id DESC LIMIT 1").fetchone()
    latest = (int(latest_row[0]), str(latest_row[1])) if latest_row else None
    return active, latest


def _backlog_key(config: ConfigStore) -> tuple[object, ...]:
    """AI 정리 대기 수의 뜻을 정하는 설정(시작일·AI 정리 시간대·프로필 주소·첨부 거르기)."""
    schedule = load_schedule(config)
    return (
        load_cutoff(config),
        (schedule.weekday.start, schedule.weekday.end, schedule.weekend.start, schedule.weekend.end),
        load_profile(config).addresses,
        tuple(sorted(skip_rule(config).extensions)),
    )


def get_setting(store: ReadStore, key: str) -> Any:
    if key in SETTING_KEYS:
        return store.config.get(key)
    row = store.writer.execute("SELECT value FROM setting WHERE key=?", (key,)).fetchone()
    return json.loads(row[0]) if row else None


def set_setting(store: Store, key: str, value: Any) -> None:
    if key in SETTING_KEYS:
        store.config.set(key, value)
        return
    with store.batch() as conn:
        conn.execute(
            "INSERT INTO setting VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, json.dumps(value)),
        )


def locked(store: ReadStore) -> bool:
    return get_setting(store, "embedding.dim") is not None


def busy(store: ReadStore) -> bool:
    return (
        store.writer.execute("SELECT 1 FROM build WHERE state IN ('running','queued','paused')").fetchone()
        is not None
    )


BUSY_MESSAGE = (
    "가져오기가 진행 중이거나 일시정지 상태라 지금은 바꿀 수 없습니다."
    " 상단 상태 배지에서 '지금 재개'로 가져오기를 끝낸 뒤 다시 시도하세요."
)
# 화면에 보이는 단계 이름(web/src/llm-settings.tsx의 LABELS와 같다).
STAGE_LABELS = {
    "triage": "등재 판정",
    "image_text": "이미지 텍스트화",
    "image_summary": "이미지 요약",
    "attachment_description": "첨부 설명",
    "mail_interpretation": "메일 요약",
    "thread_card": "스레드 카드",
    "thread_card_issues": "스레드 카드(이슈)",
    "thread_card_detail": "스레드 카드 상세",
    "signature_fields": "서명 정리",
    "person_card": "인물 카드",
    "query_rewrite": "질의 변환",
    "eval_question": "평가 질문",
    "qa_eval_judge": "답변 판정",
    "qa_eval_judge_external": "답변 판정(외부)",
    "qa_eval_judge_backup": "답변 판정(대체)",
    "qa_image": "이미지에 묻기",
    "qa_main": "메인 에이전트",
    "qa_semantic_search": "근거 찾기",
    "qa_explore": "읽기·탐색",
    "qa_verify": "근거 확인",
    "qa_inquiry": "문의 판정",
    "qa_compact": "대화 요약",
    "qa_coverage": "답 점검",
    "qa_route": "질문 분류",
}


def require_idle(store: ReadStore) -> None:
    if busy(store):
        raise HTTPException(409, BUSY_MESSAGE)


class ModelIn(BaseModel):
    model: str = Field(min_length=1, max_length=2000)
    for_rebuild: bool = False


class TrialIn(BaseModel):
    test_id: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9_-]{1,64}$")


class EndpointIn(TrialIn):
    name: str = Field(pattern=r"^[\w-]{1,64}$")
    kind: Literal["openai", "anthropic", "codex_exec", "claude_cli", "gemini"] = "openai"
    base_url: str = Field(max_length=2000)
    api_key: SecretStr | None = None
    rpm: int | None = Field(default=None, ge=1, le=10000, strict=True)
    # 연결 시험에 성공한 모델 이름. 저장할 때 모델 목록에 넣는다.
    models: list[str] = Field(default_factory=list, max_length=500)


class TestIn(TrialIn):
    model: str = Field(default="gemma4:e4b", min_length=1, max_length=200)


class DraftTestIn(EndpointIn):
    model: str = Field(min_length=1, max_length=200)


def validate_endpoint(body: EndpointIn) -> None:
    if body.kind in {"codex_exec", "claude_cli"}:
        if not body.base_url.strip() or any(c in body.base_url for c in "\r\n\x00"):
            program = "Codex" if body.kind == "codex_exec" else "Claude Code"
            raise HTTPException(400, f"{program} 실행 파일 경로를 입력하세요")
        if body.name == "ollama":
            raise HTTPException(400, "기본 Ollama 연결은 로컬 OpenAI 호환 주소여야 합니다")
        return
    try:
        parts = urlsplit(body.base_url)
    except ValueError as exc:
        raise HTTPException(400, "올바른 HTTP(S) 주소를 입력하세요") from exc
    if (
        parts.scheme not in {"http", "https"}
        or not parts.hostname
        or parts.username
        or parts.password
        or parts.query
        or parts.fragment
    ):
        raise HTTPException(400, "키나 인증 정보가 없는 HTTP(S) 주소를 입력하세요")
    if body.name == "ollama" and (
        body.kind != "openai" or parts.hostname not in {"127.0.0.1", "localhost", "::1"}
    ):
        raise HTTPException(400, "기본 Ollama 연결은 로컬 OpenAI 호환 주소여야 합니다")


class RunIn(BaseModel):
    ai_now: bool = False  # 지금 AI 정리: 시간대와 상관없이 AI 정리까지 한다(지금 동기화만)


class PstsIn(BaseModel):
    paths: list[str] = Field(min_length=1, max_length=100)


class FolderIn(BaseModel):
    entry_id: str = Field(min_length=1, max_length=4096)
    store_id: str = Field(min_length=1, max_length=4096)
    path: str = Field(default="", max_length=2000)


class OutlookIn(BaseModel):
    folders: list[FolderIn] = Field(min_length=1, max_length=1000)


class BuildIn(BaseModel):
    kind: Literal["initial", "pst_add", "rules"] = "initial"
    source_ids: list[int] | None = Field(default=None, min_length=1)


class RetryIn(BaseModel):
    step_id: int | None = None


class RebuildIn(BaseModel):
    confirmed: Literal[True]
    model: str = Field(min_length=1, max_length=2000)


class ScheduleIn(BaseModel):
    morning: str = Field(default="08:30", pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")


class FallbackIn(BaseModel):
    enabled: bool


class AttachmentSkipIn(BaseModel):
    skip_extensions: list[str] = Field(default_factory=list, max_length=200)

    @model_validator(mode="after")
    def validate_extensions(self) -> AttachmentSkipIn:
        self.skip_extensions = normalize_extensions(self.skip_extensions)
        return self


class StartDateIn(BaseModel):
    # 가져오기 시작일(로컬 날짜). null이면 전부(초기 구축 설계 "가져오기 시작일").
    date: LocalDate | None = None


class ParallelIn(BaseModel):
    parallel: int = Field(ge=1, le=MAX_LANES, strict=True)


class WindowIn(BaseModel):
    start: str
    end: str

    @model_validator(mode="after")
    def valid_window(self) -> WindowIn:
        InterpretationWindow(self.start, self.end)
        return self


class WeeklyWindowIn(BaseModel):
    weekday: WindowIn
    weekend: WindowIn


class GpuRequiredIn(BaseModel):
    model: str = Field(min_length=1, max_length=2000)
    required_gb: float = Field(ge=0, le=128, allow_inf_nan=False)


def _gpu_settings_items(data_dir: Path, names: dict[str, GpuUser]) -> list[dict[str, Any]]:
    store = Store(data_dir)
    try:
        return [
            {"model": model, "required_gb": required_gb(store.writer, model, user)}
            for model, user in sorted(names.items())
        ]
    finally:
        store.close()


def _waves(
    store: ReadStore,
    kind: str,
    state: str,
    options: dict[str, Any],
    steps: list[dict[str, Any]],
    pending: int,
    *,
    count_pending: PendingCounter | None = None,
) -> dict[str, Any] | None:
    waves = _wave_counts(store, kind, state, options, steps, pending, count_pending=count_pending)
    limit = options.get("max_waves")
    if waves is None or limit is None:
        return waves
    # 첫 배치 한도 안의 이어 처리(적재 중 생긴 복원 메일)로 정한 배치보다 더 돌았으면
    # 실제로 돈 배치 수를 보인다.
    limit = max(int(limit), int(waves["current"]))
    if waves["total"] <= limit:
        return waves
    # 배치 수가 정해진 빌드(초기 적재)는 남은 메일이 있어도 정한 배치까지만 센다.
    return {**waves, "total": limit, "remaining": max(0, limit - waves["current"])}


def _wave_counts(
    store: ReadStore,
    kind: str,
    state: str,
    options: dict[str, Any],
    steps: list[dict[str, Any]],
    pending: int,
    *,
    count_pending: PendingCounter | None = None,
) -> dict[str, Any] | None:
    if not options.get("wave_mode"):
        return None
    size = int(options.get("wave_size", WAVE_SIZES[kind]))
    completed = int(options.get("waves_completed", 0))
    if options.get("waves_done") or state == "done":
        return {"current": completed, "total": completed, "remaining": 0, "size": size, "period": None}
    if completed and str(completed + 1) not in options.get("wave_mail_ids", {}):
        remaining = (pending + size - 1) // size
        return {
            "current": completed,
            "total": completed + remaining,
            "remaining": remaining,
            "size": size,
            "period": None,
        }
    current = completed + 1
    step = next((s for s in steps if s["kind"] == "ingestion.normalize" and s["wave"] == current), None)
    checkpoint = (
        store.writer.execute("SELECT cursor FROM job_checkpoint WHERE job_id=?", (step["job_id"],)).fetchone()
        if step
        else None
    )
    ids = options.get("wave_mail_ids", {}).get(str(current))
    if ids is None and checkpoint:
        ids = json.loads(checkpoint[0]).get("mail_ids")
    period = None
    if ids is not None:
        # 정규화를 끝낸 현재 배치도 후속 단계가 남아 있다. 고정 대상을 별도 한 배치로 세어
        # 정규화 도중 전체 배치 수가 줄거나 새 메일이 현재 배치에 끼어들지 않게 한다.
        # 공용 COUNT 뒤 새 원본이 커밋되어도 다음 폴링 전까지 음수 배치 수를 보이지 않는다.
        cutoff = load_cutoff(store.config)
        wave_pending = (
            count_pending(ids, cutoff)
            if count_pending is not None
            else pending_pipeline_count(store.writer, ids, cutoff)
        )
        pending = max(0, pending - wave_pending)
        total = current + (pending + size - 1) // size
        if ids:
            query = "SELECT COALESCE(received_at,sent_at) FROM mail WHERE id IN ("
            query += ",".join("?" for _ in ids) + ")"
            dates = [
                datetime.fromisoformat(r[0]).astimezone().date().isoformat()
                for r in store.writer.execute(query, ids)
                if r[0]
            ]
            if dates:
                period = {"from": min(dates), "to": max(dates)}
    else:
        total = completed + max(1, (pending + size - 1) // size)
    return {"current": current, "total": total, "remaining": total - current, "size": size, "period": period}


def build_status(
    store: ReadStore,
    bid: int,
    *,
    pending_total: int | None = None,
    count_pending: PendingCounter | None = None,
) -> dict[str, Any]:
    row = store.writer.execute("SELECT * FROM build WHERE id=?", (bid,)).fetchone()
    if row is None:
        raise HTTPException(404, "빌드를 찾을 수 없습니다")
    steps = [
        dict(r)
        for r in store.writer.execute(
            "SELECT s.id,s.seq,s.kind,s.params,s.job_id,j.state,j.progress_done,j.progress_total,"
            " s.result, (SELECT COUNT(*) FROM job_failure f"
            " WHERE f.job_id=s.job_id AND f.resolved=0"
            " AND COALESCE(json_extract(j.params,'$.cancelled'),0)=0"
            " AND (SELECT state FROM build WHERE id=s.build_id)!='cancelled') AS failures"
            " FROM build_step s LEFT JOIN job j ON j.id=s.job_id WHERE s.build_id=? ORDER BY s.seq",
            (bid,),
        )
    ]
    for step in steps:
        result = json.loads(step["result"] or "{}")
        step["result"] = result
        if result.get("state"):
            step["state"] = result["state"]
        args = json.loads(step.pop("params"))
        step["wave"] = args.get("wave")
        source = store.writer.execute(
            "SELECT display_name FROM source WHERE id=?", (args.get("source_id"),)
        ).fetchone()
        step["source_name"] = source[0] if source else None
    options = json.loads(row["params"])
    searchable = int(
        store.writer.execute("SELECT COUNT(*) FROM index_source WHERE owner_kind='mail'").fetchone()[0]
    )
    remaining = int(
        store.writer.execute(
            "SELECT COUNT(*) FROM mail WHERE is_restored=0"
            " AND captured_event_id>normalization_attempted_event_id"
        ).fetchone()[0]
    )
    if options.get("wave_mode"):
        if pending_total is not None:
            remaining = pending_total
        else:
            cutoff = load_cutoff(store.config)
            remaining = (
                count_pending(None, cutoff)
                if count_pending is not None
                else pending_pipeline_count(store.writer, cutoff=cutoff)
            )
    totals: dict[str, int] = {}
    for step in steps:
        totals[step["kind"]] = totals.get(step["kind"], 0) + int(step["progress_done"] or 0)
    usable = row["kind"] in {"initial", "pst_add"} and (bool(options.get("usable")) or row["state"] == "done")
    current = (
        next((s for s in steps if s["state"] != "done" and s["result"].get("path") != "locked"), None)
        if row["state"] not in {"done", "cancelled"}
        else None
    )
    phase = _phase(options, current)
    now, fraction_left = _now(row["state"], current)
    ready = None
    if row["kind"] == "initial" and not usable and now is not None and phase in {"first_batch", "wave"}:
        size = int(options.get("wave_size", WAVE_SIZES["initial"]))
        mails = len(options.get("wave_mail_ids", {}).get(str(current["wave"] if current else 1), [])) or size
        seconds = ready_seconds(
            phase=str(phase),
            wave_kinds=WAVE_PIPELINE,
            current_kind=now["kind"],
            current_eta=now["eta_seconds"],
            current_fraction_left=fraction_left,
            mails=mails,
            seconds_per_mail=float(speeds(store.writer)["pipeline_seconds"]),
            shares=wave_shares(store.writer, WAVE_PIPELINE),
        )
        ready = round(seconds) if seconds is not None else None
    return {
        "id": bid,
        "kind": row["kind"],
        "state": row["state"],
        "error": row["error"],
        "pause_reason": row["pause_reason"],
        "created_at": row["created_at"],
        "steps": steps,
        "usable": usable,
        "searchable_mails": searchable,
        "remaining_mails": remaining,
        "stage_totals": totals,
        "office_pending": office_pending(store),
        "waves": _waves(
            store, row["kind"], row["state"], options, steps, remaining, count_pending=count_pending
        ),
        "phase": phase,
        "now": now,
        "ready_eta_seconds": ready,
    }


# 진행률 조회 사이의 처리 수 표본(지금 단계의 실제 속도). 서버 프로세스 하나에 하나다.
LIVE_RATE = LiveRate()


def _phase(options: dict[str, Any], current: dict[str, Any] | None) -> str | None:
    """배치 상태 줄의 구간: 첫 배치 고르기·원본 확보·물결·나머지 가져오기."""
    if not options.get("wave_mode"):
        return None
    if current is not None and current["kind"] == FIRST_BATCH:
        return "first_batch"
    if current is not None and current["kind"] in {PST_CAPTURE, COM_CAPTURE}:
        return "rest" if options.get("waves_done") else "capture"
    return "wave"


def _now(state: str, current: dict[str, Any] | None) -> tuple[dict[str, Any] | None, float | None]:
    """지금 단계의 처리 수와 남은 시간(초). 실측 속도가 없으면 남은 시간은 None이다."""
    if current is None:
        return None, None
    done = int(current["progress_done"] or 0)
    total = current["progress_total"]
    per_item = (
        LIVE_RATE.observe(
            int(current["job_id"]), done, running=state == "running" and current["state"] == "running"
        )
        if current["job_id"]
        else None
    )
    eta = (int(total) - done) * per_item if per_item is not None and total and int(total) > done else None
    fraction = (int(total) - done) / int(total) if total else None
    info = {
        "kind": current["kind"],
        "done": done,
        "total": total,
        "source_name": current["source_name"],
        "eta_seconds": round(eta) if eta is not None else None,
    }
    return info, fraction


def stage_progress(
    conn: sqlite3.Connection, bid: int | None, waits: dict[int, int] | None = None
) -> list[dict[str, Any]]:
    """물결을 단계당 한 줄로 합치고 전체 이력의 처리 수를 별도로 유지한다."""
    build = conn.execute("SELECT state FROM build WHERE id=?", (bid,)).fetchone()
    rows = conn.execute(
        "SELECT s.kind,s.build_id,s.result,j.id AS job_id,j.state,j.progress_done,"
        " COALESCE(j.finished_at,c.updated_at,j.started_at) AS last_at,"
        " (b.state!='cancelled' AND COALESCE(json_extract(j.params,'$.cancelled'),0)=0"
        " AND (j.error IS NOT NULL OR EXISTS(SELECT 1 FROM job_failure f"
        " WHERE f.job_id=j.id AND f.resolved=0))) AS error"
        " FROM build_step s LEFT JOIN job j ON j.id=s.job_id"
        " JOIN build b ON b.id=s.build_id"
        " LEFT JOIN job_checkpoint c ON c.job_id=j.id ORDER BY s.build_id,s.seq"
    ).fetchall()
    stages = []
    # 원본만 읽는 단계(처음 가져오기의 나머지 원본 가져오기 등)도 진행이 보이게 처리 단계 앞에 둔다.
    # 한 번도 돌지 않은 단계는 빈 줄이 되므로 이력이 있을 때만 보인다(2026-12-03 사용자 보고).
    capture = [kind for kind in (PST_CAPTURE, COM_CAPTURE) if any(r["kind"] == kind for r in rows)]
    for kind in (*capture, *PIPELINE):
        kinds = {kind}
        if kind == RECENT:
            # 실패 재시도는 파일·스레드 카드·메일 해석 핸들러로 나누어 실행한다.
            kinds.update((FILES, CARDS, MAILS))
        members = [r for r in rows if r["kind"] in kinds]
        current = [r for r in members if r["build_id"] == bid]
        states = [r["state"] for r in current]
        state = "queued"
        if build and build[0] not in {"done", "failed", "cancelled"}:
            if any(r["error"] for r in current) or "failed" in states:
                state = "failed"
            elif "running" in states:
                state = "running"
            elif current and all(s == "done" for s in states):
                state = "done"
            elif "done" in states:
                # 앞 배치를 끝내고 다음 배치를 기다리는 단계.
                # "대기"에 처리 수가 붙어 헷갈렸다(2026-11-26 e2e).
                state = "partial"
        elif current and all(s == "done" for s in states):
            # 끝난 빌드도 이번에 모두 끝낸 단계는 "완료"로 보인다. 실패 표시는 오류 칸이 맡는다.
            state = "done"
        stages.append(
            {
                "kind": kind,
                "state": state,
                "processed": sum(r["progress_done"] or 0 for r in current),
                "cumulative": sum(r["progress_done"] or 0 for r in members),
                "last_at": max((r["last_at"] for r in members if r["last_at"]), default=None),
                "error": "처리 실패 · 최근 오류를 확인하세요" if any(r["error"] for r in current) else None,
                # 해석 시간대 밖이라 이번 실행이 해석을 미뤘다. 화면이 이유와 시간대를 보인다.
                "deferred": kind == RECENT
                and any(json.loads(r["result"] or "{}").get("deferred") for r in current),
                "rate_wait_seconds": max(
                    (
                        (waits or {})[r["job_id"]]
                        for r in current
                        if r["job_id"] in (waits or {}) and r["state"] == "running"
                    ),
                    default=None,
                )
                if state == "running"
                else None,
            }
        )
    return stages


def recent_build_errors(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return [
        dict(row)
        for row in conn.execute(
            # 단계(작업 종류)만 함께 준다. 실패 문구는 메일 내용을 담을 수 있어 화면에 보내지 않는다.
            "SELECT f.last_at AS time,'항목 처리 실패' AS summary,j.kind AS stage FROM job_failure f"
            " LEFT JOIN job j ON j.id=f.job_id"
            " WHERE COALESCE(json_extract(j.params,'$.cancelled'),0)=0"
            " AND NOT EXISTS(SELECT 1 FROM build_step s JOIN build b ON b.id=s.build_id"
            " WHERE (s.job_id=j.id OR EXISTS(SELECT 1 FROM json_each(s.result,'$.jobs') x"
            " WHERE x.value=j.id)) AND b.state='cancelled')"
            " UNION ALL SELECT COALESCE(finished_at,created_at),'가져오기 실행 실패',NULL FROM build"
            " WHERE error IS NOT NULL AND state!='cancelled' ORDER BY time DESC LIMIT 20"
        )
    ]


def office_pending(store: ReadStore) -> int:
    skipped = skip_rule(store.config).skipped_hashes(store.writer)
    if not skipped:
        return int(
            store.writer.execute(
                "SELECT COUNT(*) FROM attachment_text WHERE status='needs_office'"
            ).fetchone()[0]
        )
    return int(
        store.writer.execute(
            "SELECT COUNT(*) FROM attachment_text WHERE status='needs_office'"
            " AND blob_hash NOT IN (SELECT value FROM json_each(?))",
            (json.dumps(sorted(skipped)),),
        ).fetchone()[0]
    )


async def write_via[R](worker: BuildWorker, action: Callable[[Store], R]) -> R:
    """요청 쪽 연결의 짧은 트랜잭션으로 바로 쓰고 적재 스레드를 깨운다(적재를 기다리지 않는다).

    이벤트 루프는 막지 않는다. 적재가 쓰기 잠금을 잠금 대기 시간보다 오래 쥐고 있으면(트랜잭션 안에서
    모델을 부르는 이전 방식의 작업) 적재 스레드 대기열로 넘겨 다음 항목 경계에서 쓴다.
    """
    try:
        return await asyncio.to_thread(worker.write_now, action)
    except sqlite3.OperationalError as exc:
        if "locked" not in str(exc) and "busy" not in str(exc):
            raise
        return await asyncio.wrap_future(worker.execute(action))


def make_router(
    get_store: Callable[[], Store],
    get_worker: Callable[[], BuildWorker],
    downloads: ModelDownloads,
    settings: Settings,
    *,
    summary_cache_ttl: float = DEFAULT_SUMMARY_CACHE_TTL,
    summary_cache_clock: Callable[[], float] = time.monotonic,
) -> APIRouter:
    summary_cache = SummaryCache(ttl=summary_cache_ttl, clock=summary_cache_clock)
    # AI 정리 대기 수는 계산이 수 초 걸리고 가져오는 동안 커밋마다 무효가 되므로, 직전 값을 먼저 보이고
    # 뒤에서 다시 센다. 시간으로는 만료하지 않는다(ttl<=0이면 캐시 없이 매번 센다).
    backlog_cache = StaleCache()
    probe_lock = threading.Lock()
    probe_state: list[tuple[Store, int, DataVersionProbe] | None] = [None]
    probe_gen = [0]

    def db_data_version(store: Store) -> tuple[int, int]:
        with probe_lock:
            current = probe_state[0]
            if current is None or current[0] is not store:
                if current is not None:
                    current[2].close()
                probe_gen[0] += 1
                probe = DataVersionProbe(store.db_path)
                store.on_close(probe.close)
                current = (store, probe_gen[0], probe)
                probe_state[0] = current
            gen, probe = current[1], current[2]
        return gen, probe.version()

    def backlog_request(store: Store) -> tuple[object, int, Callable[[], dict[str, Any]]]:
        """대기 수 캐시의 (범위, 버전, 계산). 범위는 저장소 세대와 설정이라 바뀌면 옛 값을 쓰지 않는다.

        버전을 계산의 스냅샷보다 먼저 읽는다: 그 사이 새 커밋이 생기면 스냅샷은 더 최신 값을 세고, 다음
        요청은 올라간 버전으로 다시 세므로 옛 값이 새 버전으로 남지 않는다.
        """
        data_dir, config = store.data_dir, store.config
        gen, version = db_data_version(store)

        def count(read_store: _ReadOnlyStore) -> dict[str, Any]:
            # 서버를 끄면 SQL을 멈춰(sqlite3의 "interrupted") 옛 데이터 폴더의 연결을 바로 닫는다.
            read_store.writer.set_progress_handler(backlog_cache.closing.is_set, 1000)
            return backlog(read_store.writer, config)

        return (gen, _backlog_key(config)), version, lambda: _read_snapshot(data_dir, config, count)

    @asynccontextmanager
    async def lifespan(_: object) -> AsyncIterator[None]:
        """앱의 저장소가 열린 뒤 대기 수를 뒤에서 미리 세고, 저장소를 닫기 전에 멈춘다."""
        backlog_cache.open()
        if summary_cache_ttl > 0:
            try:
                backlog_cache.prepare(*backlog_request(get_store()))
            except Exception:
                # 설정 파일이 깨져 있어도 서버는 켠다. 첫 요청이 다시 센다.
                logging.getLogger(__name__).warning(
                    "", exc_info=True, extra={"safe_event": "backlog_prepare_failed"}
                )
        try:
            yield
        finally:
            backlog_cache.close()

    r = APIRouter(prefix="/api", tags=["build"], lifespan=lifespan)
    trials = Trials()
    scans = ScanRunner(settings.data_dir)

    @r.get("/llm/tests/{test_id}")
    def trial_status(test_id: str) -> dict[str, int | bool | None]:
        return trials.get(test_id).status()

    @r.delete("/llm/tests/{test_id}")
    def trial_stop(test_id: str) -> dict[str, str]:
        trials.get(test_id).stopped.set()
        return {"status": "ok"}

    async def write(action: Callable[[Store], T]) -> T:
        return await write_via(get_worker(), action)

    async def submit(kind: str, ids: list[int] | None = None, **kwargs: Any) -> dict[str, Any]:
        bid = await write(lambda store: enqueue(store, kind, ids, **kwargs))
        get_worker().user_started()
        return {"id": bid}

    # 경로는 `def`가 기본이고 FastAPI가 요청 스레드에서 실행한다. `write`·`submit`을 기다리는 경로만
    # `async def`이며, 그 안의 설정 파일·DB·자격 증명 접근은 스레드로 넘긴다(docs/responsiveness-policy.md).
    def read(action: Callable[[_ReadOnlyStore], T]) -> T:
        """요청 스레드의 읽기 스냅샷에서 실행한다. 서버 시작 때 연 연결(`store.writer`)은 쓰지 않는다."""
        store = get_store()
        return _read_snapshot(store.data_dir, store.config, action)

    @r.get("/setup")
    def setup() -> dict[str, Any]:
        model = read(lambda store: get_setting(store, "embedding.model"))
        # 모델 파일 확인은 오래 걸릴 수 있어 읽기 스냅샷을 열어 두지 않고 한다.
        model_ready = bool(model) and cached_model(model)
        return read(lambda store: _setup(store, model, model_ready))

    def _setup(store: _ReadOnlyStore, model: Any, model_ready: bool) -> dict[str, Any]:
        done = store.writer.execute(
            "SELECT 1 FROM build WHERE kind='initial' AND (state='done' OR json_extract(params,'$.usable')=1)"
        ).fetchone()
        if done:
            step = 6
        elif store.writer.execute("SELECT 1 FROM build WHERE kind='initial'").fetchone():
            step = 5
        elif get_setting(store, "setup.ollama_tested"):
            step = 4
        elif model_ready:
            step = 3
        else:
            step = 2 if model else 1
        return {
            "completed": bool(get_setting(store, "setup.completed_at")),
            "current_step": step,
            "embedding_model": model,
            "model_locked": locked(store),
            "data_dir": str(settings.data_dir),
            "ollama_tested": bool(get_setting(store, "setup.ollama_tested")),
        }

    @r.get("/setup/env")
    def environment() -> dict[str, Any]:
        ep = load_endpoint(get_store().config, "ollama")
        return inspect_environment(settings.data_dir, ep.base_url)

    @r.get("/embedding/candidates")
    def embedding_candidates() -> dict[str, Any]:
        return {"items": candidates()}

    @r.post("/embedding/select")
    async def select_model(body: ModelIn) -> dict[str, Any]:
        def check(store: _ReadOnlyStore) -> None:
            if locked(store):
                raise HTTPException(409, "임베딩 모델이 고정되었습니다. 검색 색인 다시 만들기를 사용하세요")
            require_idle(store)

        def select() -> dict[str, Any]:
            if not body.for_rebuild:
                read(check)
            return downloads.select(body.model)

        def save(store: Store) -> None:
            require_idle(store)
            if locked(store):
                raise HTTPException(409, "임베딩 모델이 고정되었습니다")
            set_setting(store, "embedding.model", result["model"])

        try:
            result = await asyncio.to_thread(select)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if not body.for_rebuild:
            await write(save)
            if (runtime := get_worker().runtime) is not None:
                runtime.warm_query()
        return result

    @r.get("/embedding/download")
    def download_status() -> dict[str, Any]:
        result = downloads.status()
        if result["state"] == "idle":
            model = read(lambda store: get_setting(store, "embedding.model"))
            if model:
                result.update(model=model, state="ready" if cached_model(model) else "idle")
        return result

    @r.get("/llm/endpoints")
    def endpoints() -> dict[str, Any]:
        return {
            "items": [
                dict(
                    name=ep.name,
                    kind=ep.kind,
                    base_url=ep.base_url,
                    rpm=ep.rpm,
                    has_key=bool(ep.credential_name),
                    test_supported=True,
                )
                for ep in list_endpoints(get_store().config)
            ]
        }

    @r.post("/llm/endpoints")
    def endpoint_save(body: EndpointIn) -> dict[str, str]:
        validate_endpoint(body)
        store = get_store()
        # 연결도 LLM 호출마다 다시 읽으므로 적재 중에도 저장하고 다음 호출부터 쓴다.
        old = next((ep for ep in list_endpoints(store.config) if ep.name == body.name), None)
        credential = kept_credential(body.name, old)
        if body.api_key is not None:
            try:
                WindowsCredentialStore().set(body.name, body.api_key.get_secret_value())
            except Exception as exc:
                raise HTTPException(400, "Windows 자격 증명 관리자에 키를 저장하지 못했습니다") from exc
            credential = body.name
        save_endpoint(
            store.config,
            Endpoint(
                body.name,
                EndpointKind(body.kind),
                body.base_url.rstrip("/"),
                credential,
                body.rpm,
                # 화면에 없는 측정용 설정이라 저장할 때 그대로 둔다.
                old.request_tag if old is not None else False,
            ),
        )
        for model in dict.fromkeys(m.strip() for m in body.models):
            if 0 < len(model) <= 200:
                add_model(store.config, body.name, model, now_utc())
        return {"status": "ok"}

    @r.get("/llm/endpoints/{name}/key")
    def endpoint_key(name: str, response: Response) -> dict[str, str | None]:
        response.headers["Cache-Control"] = "no-store"
        try:
            ep = load_endpoint(get_store().config, name)
        except KeyError as exc:
            raise HTTPException(404, "연결을 찾을 수 없습니다") from exc
        try:
            key = WindowsCredentialStore().get(ep.credential_name) if ep.credential_name else None
        except Exception as exc:
            raise HTTPException(400, "저장된 키를 읽지 못했습니다") from exc
        return {"api_key": key}

    def kept_credential(name: str, old: Endpoint | None) -> str | None:
        """키 칸을 비웠을 때 쓸 자격 증명 이름. 저장된 연결의 키, 없으면 이 앱이 같은 이름으로 저장해 둔 키.

        설정 폴더를 새로 만들어도 Windows 자격 증명(`mailmgr:<이름>`)은 남는다. 안내문 "빈 칸이면 기존 키를
        유지"대로 그 키를 쓴다(2026-11-26 e2e: 401만 보였다).
        """
        if old and old.credential_name:
            return old.credential_name
        try:
            return name if WindowsCredentialStore().get(name) else None
        except Exception:
            return None

    def auth_hint(detail: str) -> str:
        if any(
            mark in detail
            for mark in ("401", "403", "Unauthorized", "AuthenticationError", "PermissionDenied")
        ):
            return f"{detail} · API 키를 확인하세요(키 칸을 비우면 저장된 키를 씁니다)"
        return detail

    def scoped(ep: Endpoint, api_key: str | None) -> tuple[LlmGateway, Endpoint]:
        gw = gateway(settings)
        if api_key is None:
            return gw, ep
        # 저장 전 시험 키는 메모리에만 둔다.
        memory = MemoryCredentialStore()
        memory.set(ep.name, api_key)
        scoped_gw = LlmGateway(
            memory,
            gw.chat_factory,
            gw.model_lister,
            config=gw.config,
            rate_limiter=gw.rate_limiter,
        )
        return scoped_gw, Endpoint(ep.name, ep.kind, ep.base_url, ep.name, ep.rpm)

    def redact(gw: LlmGateway, ep: Endpoint, api_key: str | None, ok: bool, detail: str) -> tuple[bool, str]:
        # 응답은 보여 주되 반사된 자격 증명 값은 제거한다.
        secret = api_key
        if secret is None and ep.credential_name:
            try:
                secret = gw.credentials.get(ep.credential_name)
            except Exception:
                return False, "자격 증명을 읽지 못했습니다"
        return ok, (detail.replace(secret, "[키 제거됨]") if secret else detail)[:2000]

    async def perform_test(
        ep: Endpoint, model: str, api_key: str | None = None, test_id: str | None = None
    ) -> dict[str, Any]:
        gw, ep = await asyncio.to_thread(scoped, ep, api_key)
        started = time.perf_counter()
        try:
            # 비동기 시험: 중지를 누르면 진행 중인 요청을 끊고, 모델 하나는 30초를 넘기지 않는다.
            ok, seconds, detail = await gw.atest_endpoint(ep, model, **trials.callbacks(test_id))
        except Exception as exc:
            ok, seconds, detail = False, round(time.perf_counter() - started, 2), type(exc).__name__
        ok, detail = await asyncio.to_thread(redact, gw, ep, api_key, ok, detail)
        return {
            "ok": ok,
            "seconds": seconds,
            "detail": detail if ok else auth_hint(detail),
            "test_supported": True,
        }

    def perform_discover(
        ep: Endpoint, api_key: str | None = None, test_id: str | None = None
    ) -> dict[str, Any]:
        """모델 이름 없이 접속을 확인하고 연결이 제공하는 모델 목록을 받는다."""
        gw, ep = scoped(ep, api_key)
        started = time.perf_counter()
        models: list[str] = []
        supported = True
        try:
            models = gw.list_models(ep, **trials.callbacks(test_id))
            ok, detail = True, f"연결 성공 · 모델 {len(models)}개"
        except NotImplementedError:
            ok, supported = True, False
            detail = "이 연결은 모델 목록을 주지 않습니다. 모델 이름을 직접 넣어 시험하세요."
        except Exception as exc:  # 연결 시험은 실패 원인을 화면에 보여 준다
            ok, detail = False, f"{type(exc).__name__}: {exc}"
        ok, detail = redact(gw, ep, api_key, ok, detail)
        return {
            "ok": ok,
            "seconds": round(time.perf_counter() - started, 2),
            "detail": detail if ok else auth_hint(detail),
            "models": models[:500],
            "listing_supported": supported,
        }

    def draft_endpoint(body: EndpointIn) -> Endpoint:
        validate_endpoint(body)
        # 같은 이름의 연결을 편집하는 동안 키를 생략하면 기존 키를 쓴다.
        old = next((ep for ep in list_endpoints(get_store().config) if ep.name == body.name), None)
        return Endpoint(
            body.name,
            EndpointKind(body.kind),
            body.base_url,
            kept_credential(body.name, old),
            body.rpm,
        )

    def saved_endpoint(name: str) -> Endpoint:
        try:
            return load_endpoint(get_store().config, name)
        except KeyError as exc:
            raise HTTPException(404, "연결을 찾을 수 없습니다") from exc

    @r.post("/llm/endpoints/discover")
    def draft_discover(body: EndpointIn) -> dict[str, Any]:
        ep = draft_endpoint(body)
        return perform_discover(ep, body.api_key.get_secret_value() if body.api_key else None, body.test_id)

    @r.post("/llm/endpoints/{name}/discover")
    def endpoint_discover(name: str, body: TrialIn | None = None) -> dict[str, Any]:
        return perform_discover(saved_endpoint(name), test_id=body.test_id if body else None)

    @r.delete("/llm/endpoints/{name}")
    def endpoint_delete(name: str) -> dict[str, str]:
        if name == "ollama":
            raise HTTPException(400, "기본 로컬 연결(ollama)은 초기 구축에 필요해 지울 수 없습니다")
        ep = saved_endpoint(name)
        store = get_store()
        stages = [
            STAGE_LABELS.get(st.stage, st.stage) for st in list_stages(store.config) if st.endpoint == name
        ]
        if stages:
            raise HTTPException(409, f"이 연결을 쓰는 단계가 있어 지울 수 없습니다: {', '.join(stages)}")
        delete_endpoint(store.config, name)
        if ep.credential_name:
            try:
                WindowsCredentialStore().delete(ep.credential_name)
            except Exception:
                logging.getLogger(__name__).warning("", extra={"safe_event": "credential_delete_failed"})
        return {"status": "ok"}

    @r.post("/llm/endpoints/test")
    async def draft_test(body: DraftTestIn) -> dict[str, Any]:
        # 연결 시험은 설정을 바꾸지 않으므로 적재 중에도 한다.
        ep = await asyncio.to_thread(draft_endpoint, body)
        return await perform_test(
            ep, body.model, body.api_key.get_secret_value() if body.api_key else None, body.test_id
        )

    @r.post("/llm/endpoints/{name}/test")
    async def endpoint_test(name: str, body: TestIn) -> dict[str, Any]:
        ep = await asyncio.to_thread(saved_endpoint, name)
        result = await perform_test(ep, body.model, test_id=body.test_id)
        # 여러 모델을 차례로 시험하므로 성공만 기록한다(실패한 다른 모델이 지우지 않게).
        if name == "ollama" and result["ok"]:
            await write(lambda store: set_setting(store, "setup.ollama_tested", True))
            if (runtime := get_worker().runtime) is not None:
                runtime.warm_rewrite()
        return result

    @r.get("/sources")
    def sources() -> dict[str, Any]:
        scope, version, count = backlog_request(get_store())
        # 값이 없을 때(막 켰거나 설정을 바꾼 직후)만 기다린다. 기다리는 동안 목록 스냅샷은 열지 않는다.
        interpretation, stale = (
            backlog_cache.get(scope, version, count) if summary_cache_ttl > 0 else (count(), False)
        )

        def load(read_store: _ReadOnlyStore) -> dict[str, Any]:
            conn = read_store.writer
            fallback = get_setting(read_store, "sync.fallback_pst") or []
            return {
                "interpretation": interpretation,
                # 직전 값을 먼저 보이는 중(뒤에서 다시 세고 다음 요청부터 새 값)
                "interpretation_stale": stale,
                "office_pending": office_pending(read_store),
                "items": [
                    dict(row, fallback=row["id"] in fallback and row["status"] != "unregistered")
                    for row in conn.execute(
                        "SELECT s.*, (SELECT COUNT(DISTINCT mail_id) FROM mail_copy c"
                        " WHERE c.source_id=s.id) AS mail_count,"
                        " (SELECT COUNT(*) FROM folder f WHERE f.source_id=s.id AND watched=1)"
                        " AS folder_count"
                        " FROM source s ORDER BY s.id"
                    )
                ],
            }

        return read(load)

    @r.get("/settings/office")
    def office_settings() -> dict[str, Any]:
        return read(
            lambda store: {
                "enabled": office_enabled(store.config),
                "available": office_installed(),
                "pending": office_pending(store),
                "detected_types": dict(
                    store.writer.execute(
                        "SELECT detected_type,COUNT(*) FROM attachment_text GROUP BY detected_type"
                    ).fetchall()
                ),
            }
        )

    @r.get("/settings/gpu")
    def gpu_settings() -> dict[str, Any]:
        return {"items": _gpu_settings_items(settings.data_dir, read(_gpu_models))}

    def _gpu_models(store: _ReadOnlyStore) -> dict[str, GpuUser]:
        embedding = get_setting(store, "embedding.model") or "nlpai-lab/KURE-v3"
        # GPU를 쓰는 이 PC의 모델만 보인다. 사내·외부 API·CLI 연결 모델은 필요량을 정할 일이 없다.
        names: dict[str, GpuUser] = {
            st.model: "ollama" for st in list_stages(store.config) if st.endpoint == "ollama"
        }
        names[embedding] = "embedding"
        reranker = get_setting(store, "search.reranker_model")
        if reranker:
            names[reranker] = "reranker"
        names.update(
            {
                row[0][len(REQUIRED_PREFIX) :]: "ollama"
                for row in store.writer.execute("SELECT key FROM setting WHERE key LIKE 'gpu.required_gb.%'")
                if row[0][len(REQUIRED_PREFIX) :] not in names
            }
        )
        return names

    @r.post("/settings/gpu")
    async def save_gpu_settings(body: GpuRequiredIn) -> dict[str, str]:
        await write(lambda store: set_setting(store, REQUIRED_PREFIX + body.model, body.required_gb))
        return {"status": "ok"}

    @r.post("/settings/office")
    def save_office_settings(body: FallbackIn) -> dict[str, bool]:
        get_store().config.set(OFFICE_SETTING, body.enabled)
        return {"enabled": body.enabled}

    @r.get("/settings/attachments")
    def attachment_settings() -> dict[str, Any]:
        return read(
            lambda store: {
                "skip_extensions": sorted(skip_rule(store.config).extensions),
                "counts": extension_counts(store.writer),
            }
        )

    @r.put("/settings/attachments")
    def save_attachment_settings(body: AttachmentSkipIn) -> dict[str, Any]:
        config = get_store().config
        old_rule = skip_rule(config)
        new_exts = body.skip_extensions
        new_rule = SkipRule(frozenset(new_exts))
        config.set(SKIP_SETTING, new_exts)

        def summarize(store: _ReadOnlyStore) -> dict[str, Any]:
            old_hashes = old_rule.skipped_hashes(store.writer)
            new_hashes = new_rule.skipped_hashes(store.writer)
            return {
                "skip_extensions": new_exts,
                "counts": extension_counts(store.writer),
                "newly_skipped": len(new_hashes - old_hashes),
                "reopened": len(old_hashes - new_hashes),
            }

        return read(summarize)

    @r.get("/settings/interpretation-window")
    def interpretation_window() -> dict[str, str]:
        window = load_schedule(get_store().config).weekday
        return {"start": window.start, "end": window.end}

    @r.post("/settings/interpretation-window")
    def save_interpretation_window(body: WindowIn) -> dict[str, str]:
        get_store().config.set(WINDOW_KEY, body.model_dump())
        return body.model_dump()

    @r.get("/settings/interpretation-schedule")
    def interpretation_schedule() -> WeeklyWindowIn:
        schedule = load_schedule(get_store().config)
        return WeeklyWindowIn(
            weekday=WindowIn(start=schedule.weekday.start, end=schedule.weekday.end),
            weekend=WindowIn(start=schedule.weekend.start, end=schedule.weekend.end),
        )

    @r.post("/settings/interpretation-schedule")
    def save_interpretation_schedule(body: WeeklyWindowIn) -> WeeklyWindowIn:
        get_store().config.set(WINDOW_KEY, body.model_dump())
        return body

    @r.get("/settings/interpretation-parallel")
    def interpretation_parallel() -> dict[str, int]:
        return {"parallel": load_parallel(get_store().config)}

    @r.post("/settings/interpretation-parallel")
    def save_interpretation_parallel(body: ParallelIn) -> dict[str, int]:
        # 해석 작업은 묶음마다 이 값을 읽으므로 진행 중인 해석도 다음 묶음부터 쓴다.
        get_store().config.set(PARALLEL_KEY, body.parallel)
        return {"parallel": body.parallel}

    @r.get("/settings/start-date")
    def start_date() -> dict[str, Any]:
        value = load_start_date(get_store().config)
        return read(
            lambda store: {
                "date": value.isoformat() if value else None,
                "scan": get_setting(store, SCAN_KEY),
                "stored": stored_days(store.writer),
                "speeds": speeds(store.writer),
                "first_batch": WAVE_SIZES["initial"],
            }
        )

    @r.post("/settings/start-date")
    async def save_start(body: StartDateIn) -> dict[str, Any]:
        def refetch(store: _ReadOnlyStore) -> list[int] | None:
            """다시 가져올 PST. 가져올 곳이 없으면 None(Outlook 폴더만 있으면 빈 목록)."""
            if not get_setting(store, "setup.completed_at"):
                return None
            ids = [
                int(row[0])
                for row in store.writer.execute(
                    "SELECT id FROM source WHERE kind='pst' AND status!='unregistered' ORDER BY id"
                )
            ]
            outlook = store.writer.execute(
                "SELECT 1 FROM source WHERE kind='outlook' AND status='active'"
            ).fetchone()
            return ids if ids or outlook else None

        def save() -> list[int] | None:
            config = get_store().config
            old = load_start_date(config)
            save_start_date(config, body.date)
            # 앞당기거나 비우면 빠졌던 메일을 지금 가져온다. 늦추면 저장만 하고 기간 밖 메일은 숨긴다.
            earlier = old is not None and (body.date is None or body.date < old)
            return read(refetch) if earlier else None

        ids = await asyncio.to_thread(save)
        build = None if ids is None else (await submit("pst_add", ids))["id"]
        return {"date": body.date.isoformat() if body.date else None, "build": build}

    @r.post("/sources/scan")
    def scan_start() -> dict[str, Any]:
        return scans.start()

    @r.get("/sources/scan")
    def scan_status() -> dict[str, Any]:
        status = scans.status()
        if status["state"] != "running":
            status["result"] = read(lambda store: get_setting(store, SCAN_KEY))
        return status

    @r.post("/sources/scan/stop")
    def scan_stop() -> dict[str, str]:
        scans.stop()
        return {"status": "ok"}

    @r.post("/sources/{source_id}/fallback")
    async def fallback_source(source_id: int, body: FallbackIn) -> dict[str, str]:
        def update(store: Store) -> None:
            source = store.writer.execute(
                "SELECT kind,status FROM source WHERE id=?", (source_id,)
            ).fetchone()
            if not source or source["kind"] != "pst" or source["status"] == "unregistered":
                raise HTTPException(400, "등록된 PST만 선택하세요")
            ids = set(get_setting(store, "sync.fallback_pst") or [])
            if body.enabled:
                ids.add(source_id)
            else:
                ids.discard(source_id)
            set_setting(store, "sync.fallback_pst", sorted(ids))

        await write(update)
        return {"status": "ok"}

    @r.post("/runs/{kind}")
    async def run_start(
        kind: Literal["hourly", "nightly", "sync"], body: RunIn | None = None
    ) -> dict[str, Any]:
        ai_now = bool(body and body.ai_now)
        if ai_now and kind != "sync":
            raise HTTPException(400, "지금 AI 정리는 지금 동기화로만 요청할 수 있습니다")
        result = await submit(kind, params={"ai_now": True}) if ai_now else await submit(kind)
        if result["id"] is None:
            await asyncio.to_thread(log_run, settings, kind, "skipped")
        result["status"] = "accepted" if result["id"] else "skipped"
        return result

    @r.post("/notify")
    async def notify() -> dict[str, str]:
        await write(lambda store: notify_decisions(store, settings))
        return {"status": "ok"}

    @r.get("/schedule")
    def schedule_status() -> dict[str, Any]:
        return {
            "items": TaskScheduler(settings).status(),
            "morning": read(lambda store: get_setting(store, "schedule.morning")) or "08:30",
        }

    @r.post("/schedule/register")
    async def schedule_register(body: ScheduleIn) -> dict[str, Any]:
        items = await asyncio.to_thread(TaskScheduler(settings).register, body.morning)
        if any(item["kind"] == "morning" and item["ok"] for item in items):
            await write(lambda store: set_setting(store, "schedule.morning", body.morning))
        return {"items": items}

    @r.post("/schedule/unregister")
    def schedule_unregister() -> dict[str, Any]:
        return {"items": TaskScheduler(settings).unregister()}

    @r.post("/sources/pst")
    async def pst_add(body: PstsIn) -> dict[str, Any]:
        def add(store: Store) -> dict[str, Any]:
            items = add_psts(settings.data_dir, body.paths)
            result: dict[str, Any] = {"items": items}
            ids = list(dict.fromkeys(item["id"] for item in items if "id" in item))
            initial_started = store.writer.execute("SELECT 1 FROM build WHERE kind='initial'").fetchone()
            if ids and (get_setting(store, "setup.completed_at") or initial_started):
                result["build"] = {"id": enqueue(store, "pst_add", ids)}
            return result

        added = await write(add)
        if "build" in added:
            get_worker().user_started()
        return added

    @r.post("/sources/pst/browse")
    def pst_browse() -> dict[str, Any]:
        try:
            return {"paths": browse_pst()}
        except Exception as exc:
            raise HTTPException(400, "파일 열기 창을 띄우지 못했습니다. 경로를 직접 입력하세요") from exc

    @r.post("/sources/{source_id}/unregister")
    async def unregister(source_id: int) -> dict[str, str]:
        def remove(store: Store) -> None:
            require_idle(store)
            with store.batch() as conn:
                unregister_source(conn, source_id)

        try:
            await write(remove)
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc
        return {"status": "ok"}

    @r.post("/outlook/folders")
    def folders() -> dict[str, Any]:
        try:
            return {"items": outlook_folders()}
        except Exception as exc:
            raise HTTPException(
                400, "Outlook 폴더를 읽지 못했습니다. Outlook 설치와 프로필을 확인하세요"
            ) from exc

    @r.post("/sources/outlook")
    def outlook_add(body: OutlookIn) -> dict[str, Any]:
        read(require_idle)
        try:
            ids = add_outlook(settings.data_dir, [f.model_dump() for f in body.folders])
        except Exception as exc:
            raise HTTPException(400, "Outlook 감시 폴더를 등록하지 못했습니다") from exc
        return {"source_ids": ids}

    @r.post("/builds")
    async def build_start(body: BuildIn) -> dict[str, Any]:
        def check_state(store: _ReadOnlyStore) -> Any:
            """가져오기를 시작할 수 있는 상태인지 보고 임베딩 모델 이름을 돌려준다."""
            if body.kind == "pst_add" and not get_setting(store, "setup.completed_at"):
                raise HTTPException(409, "초기 구축을 먼저 완료하세요")
            if body.kind == "initial":
                require_idle(store)
                if get_setting(store, "setup.completed_at"):
                    raise HTTPException(409, "이미 구축을 완료했습니다")
            return get_setting(store, "embedding.model")

        def check_sources(store: _ReadOnlyStore) -> None:
            if body.kind == "initial" and not get_setting(store, "setup.ollama_tested"):
                raise HTTPException(409, "로컬 Ollama 연결 시험에 먼저 성공해야 합니다")
            registered = {
                row[0] for row in store.writer.execute("SELECT id FROM source WHERE status!='unregistered'")
            }
            if body.kind != "rules" and not registered:
                raise HTTPException(409, "가져올 곳(PST·Outlook 폴더)을 먼저 등록하세요")
            if not registered.issuperset(body.source_ids or ()):
                raise HTTPException(400, "등록된 가져올 곳을 선택하세요")

        def check() -> None:
            model = read(check_state)
            # 모델 파일 확인은 오래 걸릴 수 있어 읽기 스냅샷을 열어 두지 않고 한다.
            if body.kind == "initial" and not (model and cached_model(model)):
                raise HTTPException(409, "임베딩 모델을 먼저 준비하세요")
            read(check_sources)

        await asyncio.to_thread(check)
        return await submit(body.kind, body.source_ids)

    @r.get("/builds/current")
    def current() -> dict[str, Any]:
        worker = get_worker()

        def load(read_store: _ReadOnlyStore) -> dict[str, Any]:
            conn = read_store.writer
            stamp = _build_stamp(conn)
            rows = conn.execute(
                "SELECT id FROM build ORDER BY CASE state WHEN 'running' THEN 0 WHEN 'queued' THEN 1"
                " WHEN 'paused' THEN 2 WHEN 'failed' THEN 3 ELSE 4 END, id DESC LIMIT 20"
            ).fetchall()

            skip = skip_rule(read_store.config)

            def count_pending(mail_ids: Sequence[int] | None, cutoff: str | None) -> int:
                scope = tuple(mail_ids) if mail_ids is not None else None
                return summary_cache.get_or_compute(
                    stamp,
                    ("pending_pipeline_count", cutoff, scope, tuple(sorted(skip.extensions))),
                    lambda: (
                        pending_pipeline_count(conn, cutoff=cutoff, skip=skip)
                        if mail_ids is None
                        else pending_pipeline_count(conn, mail_ids, cutoff, skip=skip)
                    ),
                )

            # 미처리 수는 모든 빌드가 같은 저장소를 보므로 한 응답에서 한 번만 센다.
            pending_total = count_pending(None, load_cutoff(read_store.config)) if rows else 0
            items = [
                build_status(
                    read_store,
                    row[0],
                    pending_total=pending_total,
                    count_pending=count_pending,
                )
                for row in rows
            ]
            for item in items:
                # 멈춤 요청 뒤 묶음 경계까지는 아직 running이다. 화면이 "일시정지하는 중"을 보이게 한다.
                item["pausing"] = item["state"] in {"queued", "running"} and worker.pausing(item["id"])
                item["cancelling"] = item["state"] in {"queued", "running"} and worker.cancelling(item["id"])
                item["gpu_waiting"] = worker.gpu_waiting(item["id"])
            return {
                "current": items[0] if items else None,
                "items": items,
                "stages": stage_progress(
                    conn, items[0]["id"] if items else None, rate_waits(read_store.data_dir)
                ),
                "recent_errors": recent_build_errors(conn),
                "hourly_skipped": get_setting(read_store, "schedule.hourly_skipped"),
                "activity": worker.activity_status(),
            }

        return read(load)

    @r.post("/builds/resume-now")
    async def resume_now() -> dict[str, str]:
        await write(get_worker().resume_now)
        return {"status": "ok"}

    @r.post("/builds/{bid}/pause")
    def pause(bid: int) -> dict[str, str]:
        row = read(
            lambda store: store.writer.execute("SELECT state FROM build WHERE id=?", (bid,)).fetchone()
        )
        if row is None:
            raise HTTPException(404, "빌드를 찾을 수 없습니다")
        if row[0] not in {"queued", "running"}:
            raise HTTPException(409, "진행 중인 빌드만 일시정지할 수 있습니다")
        get_worker().pause(bid)
        return {"status": "requested"}

    @r.post("/builds/{bid}/resume")
    async def resume_build(bid: int) -> dict[str, str]:
        worker = get_worker()
        if worker.cancelling(bid):
            raise HTTPException(409, "취소 중인 빌드는 재개할 수 없습니다")
        try:
            # 일시정지하는 중이면 메모리의 멈춤 요청만 철회하고, 멈춘 빌드는 바로 대기로 되돌린다.
            await write(lambda store: worker.request_resume(store, bid))
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"status": "ok"}

    @r.post("/builds/{bid}/cancel")
    async def cancel(bid: int) -> dict[str, str]:
        worker = get_worker()
        try:
            state = await write(lambda store: worker.request_cancel(store, bid))
            if state != "running":
                await write(lambda store: worker.finish_cancel(store, bid))
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"status": "requested"}

    @r.get("/builds/{bid}/failures")
    def failures(bid: int) -> dict[str, Any]:
        def load(read_store: _ReadOnlyStore) -> dict[str, Any]:
            conn = read_store.writer
            build = conn.execute("SELECT state FROM build WHERE id=?", (bid,)).fetchone()
            if build is None:
                raise HTTPException(404, "빌드를 찾을 수 없습니다")
            if build["state"] == "cancelled":
                return {"items": []}
            items = []
            for row in conn.execute(
                "SELECT f.id,f.item_ref,f.stage,f.attempts,s.id AS step_id,s.kind FROM build_step s"
                " JOIN job_failure f ON f.job_id=s.job_id WHERE s.build_id=? AND f.resolved=0"
                " AND COALESCE((SELECT json_extract(params,'$.cancelled') FROM job WHERE id=s.job_id),0)=0"
                " ORDER BY s.seq,f.id",
                (bid,),
            ):
                item = dict(row)
                ref = row["item_ref"]
                title = None
                if ref.startswith("mail:") and ref[5:].isdigit():
                    got = conn.execute("SELECT subject FROM mail WHERE id=?", (int(ref[5:]),)).fetchone()
                    title = got[0] if got else None
                elif ref.startswith("thread:") and ref[7:].isdigit():
                    got = conn.execute("SELECT title FROM thread WHERE id=?", (int(ref[7:]),)).fetchone()
                    title = got[0] if got else "제목 없는 스레드"
                elif ref.startswith("pst:"):
                    parts = ref.split(":")
                    src = conn.execute("SELECT display_name FROM source WHERE id=?", (parts[1],)).fetchone()
                    folder = conn.execute(
                        "SELECT path FROM folder WHERE source_id=? AND folder_key=?", (parts[1], parts[2])
                    ).fetchone()
                    title = (
                        f"{src[0] if src else 'PST'} · {folder[0] if folder else parts[2]}"
                        f" · 메일 {int(parts[3]) + 1}"
                    )
                else:
                    h = ref.rsplit(":", 1)[-1]
                    got = conn.execute(
                        "SELECT filename FROM attachment WHERE blob_hash=? ORDER BY id LIMIT 1", (h,)
                    ).fetchone()
                    title = got[0] if got else "본문 이미지"
                item.update(
                    label=title or "제목 없는 메일",
                    error="항목을 처리하지 못했습니다. 다시 시도하세요.",
                )
                items.append(item)
            return {"items": items}

        return read(load)

    @r.post("/builds/{bid}/retry")
    async def retry_build(bid: int, body: RetryIn) -> dict[str, Any]:
        def load(read_store: _ReadOnlyStore) -> tuple[str, list[tuple[str, dict[str, Any]]]]:
            conn = read_store.writer
            build = conn.execute("SELECT state FROM build WHERE id=?", (bid,)).fetchone()
            if build is None:
                raise HTTPException(404, "빌드를 찾을 수 없습니다")
            state = str(build["state"])
            if state not in {"done", "failed"}:
                raise HTTPException(409, "빌드가 끝난 뒤 다시 시도하세요")
            steps: list[tuple[str, dict[str, Any]]] = []
            for step in conn.execute("SELECT * FROM build_step WHERE build_id=? ORDER BY seq", (bid,)):
                if body.step_id is not None and step["id"] != body.step_id:
                    continue
                if conn.execute(
                    "SELECT 1 FROM job_failure f JOIN job j ON j.id=f.job_id"
                    " WHERE f.job_id=? AND f.resolved=0"
                    " AND COALESCE(json_extract(j.params,'$.cancelled'),0)=0",
                    (step["job_id"],),
                ).fetchone():
                    params = json.loads(step["params"])
                    # 재시도는 원래 작업의 실패 항목만 다시 한다. 원래 단계의 물결 인자를 가져오면
                    # 재시도 빌드가 새 물결을 고르려다 시작하지 못한다(물결 크기는 초기 구축·동기화에만 있음).
                    for key in ("wave", "wave_limit", "mail_ids"):
                        params.pop(key, None)
                    params.update(retry_failed=True, retry_job_id=step["job_id"])
                    if step["kind"] == RECENT:
                        # 합친 단계의 실패 재시도는 파일 → 카드 → 메일 순서이며 시간대를 무시한다.
                        steps.extend((kind, params) for kind in (FILES, CARDS, MAILS))
                    else:
                        steps.append((step["kind"], params))
            return state, steps

        state, steps = await asyncio.to_thread(read, load)
        if not steps:
            if state == "failed":
                worker = get_worker()
                await write(lambda own: worker.request_resume(own, bid))
                return {"id": bid}
            raise HTTPException(409, "다시 시도할 실패 항목이 없습니다")
        return await submit("retry", steps=steps)

    @r.post("/setup/complete")
    async def complete() -> dict[str, str]:
        def save(store: Store) -> None:
            if not store.writer.execute(
                "SELECT 1 FROM build WHERE kind='initial'"
                " AND (state='done' OR json_extract(params,'$.usable')=1)"
            ).fetchone():
                raise HTTPException(409, "첫 물결의 검색 색인을 먼저 완료하세요")
            set_setting(store, "setup.completed_at", now_utc())

        await write(save)
        return {"status": "ok"}

    @r.post("/index/rebuild")
    async def rebuild(body: RebuildIn) -> dict[str, Any]:
        def check() -> str:
            read(require_idle)
            try:
                model = validate_model(body.model)
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from exc
            if not cached_model(model):
                raise HTTPException(409, "새 임베딩 모델을 먼저 준비하세요")
            read(require_idle)
            return model

        model = await asyncio.to_thread(check)
        return await submit("rebuild_index", params={"model": model})

    return r
