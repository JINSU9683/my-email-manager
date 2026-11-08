"""조립: 저장소 열기·마이그레이션, 기본 LLM 설정, 작업 처리기 묶음. 기능 모듈을 서로 잇는 곳은 여기뿐이다."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path

from mailmgr.app.config import Settings
from mailmgr.core.jobs import JobHandler
from mailmgr.core.llm import (
    LLM_MIGRATIONS,
    DataClass,
    Endpoint,
    EndpointKind,
    LlmGateway,
    StageConfig,
    WindowsCredentialStore,
    save_endpoint,
    save_stage,
)
from mailmgr.core.store import CORE_MIGRATIONS, Store
from mailmgr.features.ingestion.normalize import NORMALIZE, NormalizeJob
from mailmgr.features.ingestion.okf import OKF_RENDER, OkfRenderJob
from mailmgr.features.ingestion.schema import INGESTION_MIGRATIONS
from mailmgr.features.triage.adapters.toast import show_toast
from mailmgr.features.triage.domain.rules import DEFAULT_SYSTEM_PROMPT
from mailmgr.features.triage.schema import TRIAGE_MIGRATIONS
from mailmgr.features.triage.service import (
    LLM_STAGE,
    TRIAGE,
    TriageJob,
    auto_excluded_since,
    current_state,
    gateway_classifier,
    get_notice,
    set_notice,
    surface_requests,
)

MIGRATIONS = [*CORE_MIGRATIONS, *LLM_MIGRATIONS, *INGESTION_MIGRATIONS, *TRIAGE_MIGRATIONS]

LOCAL_ENDPOINT = Endpoint(
    name="ollama",
    kind=EndpointKind.OPENAI,
    base_url="http://127.0.0.1:11434/v1",
    allowed=frozenset({DataClass.PUBLIC, DataClass.COMPANY_MAIL}),
)
LAST_NOTICE = "last_notified_at"
DEFAULT_TRIAGE_MODEL = "gemma4:e4b"  # 등재 판정 설계 "샘플 실측"


def open_store(data_dir: Path) -> Store:
    store = Store(data_dir)
    store.migrate(MIGRATIONS)
    with store.batch() as conn:
        ensure_default_llm(conn)
    return store


def ensure_default_llm(conn: sqlite3.Connection) -> None:
    """처음 실행: 로컬 Ollama endpoint와 등재 판정 단계를 만든다. 사용자가 바꾼 설정은 건드리지 않는다."""
    if conn.execute("SELECT 1 FROM llm_endpoint WHERE name = ?", (LOCAL_ENDPOINT.name,)).fetchone() is None:
        save_endpoint(conn, LOCAL_ENDPOINT)
    if conn.execute("SELECT 1 FROM llm_stage WHERE stage = ?", (LLM_STAGE,)).fetchone() is None:
        save_stage(
            conn,
            StageConfig(
                LLM_STAGE,
                LOCAL_ENDPOINT.name,
                DEFAULT_TRIAGE_MODEL,
                system_prompt=DEFAULT_SYSTEM_PROMPT,
                max_tokens=512,
            ),
        )


def gateway(settings: Settings) -> LlmGateway:
    return LlmGateway(WindowsCredentialStore(), settings.data_dir / "logs")


def handlers(store: Store, settings: Settings, llm: LlmGateway | None) -> Mapping[str, JobHandler]:
    """이벤트 구독 작업 묶음: 정규화 → 등재 판정 → 메일 Markdown."""
    return {
        NORMALIZE: NormalizeJob(store.blobs),
        TRIAGE: TriageJob(gateway_classifier(llm) if llm is not None else None),
        OKF_RENDER: OkfRenderJob(settings.data_dir / "okf", triage_state=current_state),
    }


def notify_decisions(
    store: Store,
    settings: Settings,
    now: datetime | None = None,
    toast: Callable[[str, str, str], bool] = show_toast,
) -> tuple[int, int]:
    """아침 알림: 오늘 보여 줄 판단 요청을 고르고, 열린 요청과 지난 알림 뒤 자동 제외된 메일 수를 알린다.

    (열린 판단 요청 수, 자동 제외 메일 수)를 돌려준다.
    """
    at = now or datetime.now(UTC)
    with store.batch() as conn:
        surface_requests(conn, at)
        open_count = int(
            conn.execute(
                "SELECT COUNT(*) FROM decision_request WHERE status = 'open' AND shown_at IS NOT NULL"
            ).fetchone()[0]
        )
        excluded = len(auto_excluded_since(conn, get_notice(conn, LAST_NOTICE)))
        stamp = at.astimezone(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        set_notice(conn, LAST_NOTICE, stamp)
    parts = []
    if open_count:
        parts.append(f"확인할 판단 요청 {open_count}개")
    if excluded:
        parts.append(f"자동 제외된 메일 {excluded}통")
    if parts:
        target = "decisions" if open_count else "excluded"
        toast(
            "이메일 매니저",
            ", ".join(parts) + "이 있습니다.",
            f"http://127.0.0.1:{settings.port}/#{target}",
        )
    return open_count, excluded
