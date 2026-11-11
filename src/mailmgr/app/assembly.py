"""조립: 저장소 열기·마이그레이션, 기본 LLM 설정, 작업 처리기 묶음. 기능 모듈을 서로 잇는 곳은 여기뿐이다."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path

from mailmgr.app.config import Settings
from mailmgr.app.gpu import GpuMonitor, remember_ollama
from mailmgr.app.interpretation import WINDOW_KEY, load_window
from mailmgr.app.schema import APP_MIGRATIONS
from mailmgr.app.search_runtime import QUERY_REWRITE_STAGE, SearchRuntime
from mailmgr.app.viewer_settings import viewer_settings
from mailmgr.core.embedding import LocalEmbedding, check_model
from mailmgr.core.jobs import GpuLease, JobHandler
from mailmgr.core.llm import (
    LLM_MIGRATIONS,
    DataClass,
    Endpoint,
    EndpointKind,
    LlmGateway,
    StageConfig,
    WindowsCredentialStore,
    load_endpoint,
    load_stage,
    save_endpoint,
    save_stage,
)
from mailmgr.core.store import CORE_MIGRATIONS, Store
from mailmgr.features.attachments.adapters.office_com import ComOfficeReader, installed
from mailmgr.features.attachments.office import OFFICE, OFFICE_SETTING, OfficeJob
from mailmgr.features.attachments.schema import ATTACHMENTS_MIGRATIONS
from mailmgr.features.attachments.service import (
    EXTRACT,
    ExtractJob,
)
from mailmgr.features.ingestion.normalize import NORMALIZE, NormalizeJob
from mailmgr.features.ingestion.okf import OKF_RENDER, BlobText, OkfRenderJob
from mailmgr.features.ingestion.read import MailReader
from mailmgr.features.ingestion.schema import INGESTION_MIGRATIONS
from mailmgr.features.interpretation.adapters.ollama import unload, unload_all
from mailmgr.features.interpretation.domain.rules import DESCRIPTION_SYSTEM_PROMPT, MAIL_SYSTEM_PROMPT
from mailmgr.features.interpretation.recent import RECENT, RecentJob
from mailmgr.features.interpretation.schema import INTERPRETATION_MIGRATIONS
from mailmgr.features.interpretation.service import (
    DESCRIPTION_STAGE,
    FILES,
    MAIL_STAGE,
    MAILS,
    VISION_STAGE,
    FilesJob,
    MailsJob,
)
from mailmgr.features.search.evaluation import EVAL_QUESTION_STAGE
from mailmgr.features.search.schema import SEARCH_MIGRATIONS
from mailmgr.features.search.service import INDEX, IndexJob, chunk_text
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
from mailmgr.features.viewer.service import Viewer

MIGRATIONS = [
    *CORE_MIGRATIONS,
    *LLM_MIGRATIONS,
    *INGESTION_MIGRATIONS,
    *TRIAGE_MIGRATIONS,
    *ATTACHMENTS_MIGRATIONS,
    *INTERPRETATION_MIGRATIONS,
    *APP_MIGRATIONS,
    *SEARCH_MIGRATIONS,
]

LOCAL_ENDPOINT = Endpoint(
    name="ollama",
    kind=EndpointKind.OPENAI,
    base_url="http://127.0.0.1:11434",
    allowed=frozenset({DataClass.PUBLIC, DataClass.COMPANY_MAIL}),
)
LAST_NOTICE = "last_notified_at"
DEFAULT_TRIAGE_MODEL = "gemma4:e4b"  # 등재 판정 설계 "샘플 실측"
DEFAULT_VISION_MODEL = "qwen3-vl:8b-instruct"  # 첨부와 이미지 텍스트화 설계, PoC-6
DEFAULT_SUMMARY_MODEL = "gemma4:e4b"


def viewer_services(
    store: Store,
) -> tuple[Viewer, Callable[[int, int], dict[str, object]], Callable[[], None]]:
    """요청별 읽기 연결과 기능 간 조회 함수를 연결한다."""
    conn = store.reader()

    def summary(mid: int) -> str | None:
        row = conn.execute(
            "SELECT summary FROM mail_interpretation WHERE mail_id=? AND status='done'", (mid,)
        ).fetchone()
        return str(row[0])[:100] if row else None

    def evidence(mid: int, cid: int) -> dict[str, object]:
        row = conn.execute("SELECT owner_kind,owner_key,part FROM index_chunk WHERE id=?", (cid,)).fetchone()
        if row is None:
            raise KeyError(cid)
        attachment_id = None
        if row["owner_kind"] == "mail":
            if row["owner_key"] != str(mid):
                raise KeyError(cid)
        else:
            ref = conn.execute(
                "SELECT id FROM attachment WHERE mail_id=? AND blob_hash=? ORDER BY ordinal LIMIT 1",
                (mid, row["owner_key"]),
            ).fetchone()
            image = conn.execute(
                "SELECT 1 FROM body_image WHERE mail_id=? AND blob_hash=?", (mid, row["owner_key"])
            ).fetchone()
            if ref is None and image is None:
                raise KeyError(cid)
            attachment_id = ref[0] if ref else None
        return {
            "text": chunk_text(conn, cid),
            "part": row["part"],
            "attachment_id": attachment_id,
            "blob_hash": row["owner_key"] if row["owner_kind"] != "mail" else None,
        }

    return (
        Viewer(
            MailReader(conn, store.blobs, current_state),
            store.data_dir / "okf",
            summary,
            block_external_images=viewer_settings(conn)["block_external_images"],
        ),
        evidence,
        conn.close,
    )


def open_store(data_dir: Path) -> Store:
    store = Store(data_dir)
    store.migrate(MIGRATIONS)
    with store.batch() as conn:
        ensure_default_llm(conn)
        conn.execute(
            "INSERT OR IGNORE INTO setting(key,value) VALUES (?,?)",
            (WINDOW_KEY, json.dumps({"start": "02:00", "end": "07:00"})),
        )
    return store


def ensure_default_llm(conn: sqlite3.Connection) -> None:
    """처음 실행: 로컬 Ollama endpoint와 기본 단계를 만든다. 사용자가 바꾼 설정은 건드리지 않는다."""
    if conn.execute("SELECT 1 FROM llm_endpoint WHERE name = ?", (LOCAL_ENDPOINT.name,)).fetchone() is None:
        save_endpoint(conn, LOCAL_ENDPOINT)
    defaults = [
        StageConfig(
            LLM_STAGE,
            LOCAL_ENDPOINT.name,
            DEFAULT_TRIAGE_MODEL,
            system_prompt=DEFAULT_SYSTEM_PROMPT,
            max_tokens=256,
            thinking=False,
            response_format="json",
        ),
        StageConfig(VISION_STAGE, LOCAL_ENDPOINT.name, DEFAULT_VISION_MODEL, max_tokens=2048),
        StageConfig(
            DESCRIPTION_STAGE,
            LOCAL_ENDPOINT.name,
            DEFAULT_SUMMARY_MODEL,
            system_prompt=DESCRIPTION_SYSTEM_PROMPT,
            max_tokens=2048,
        ),
        StageConfig(
            MAIL_STAGE,
            LOCAL_ENDPOINT.name,
            DEFAULT_SUMMARY_MODEL,
            system_prompt=MAIL_SYSTEM_PROMPT,
            max_tokens=2048,
        ),
        StageConfig(
            QUERY_REWRITE_STAGE,
            LOCAL_ENDPOINT.name,
            DEFAULT_SUMMARY_MODEL,
            max_tokens=256,
            timeout=8,
            retries=0,
            thinking=False,
            response_format="json",
        ),
        StageConfig(
            EVAL_QUESTION_STAGE, LOCAL_ENDPOINT.name, DEFAULT_SUMMARY_MODEL, max_tokens=4096, num_ctx=32768
        ),
    ]
    for st in defaults:
        if (
            st.stage == QUERY_REWRITE_STAGE
            and conn.execute("SELECT 1 FROM setting WHERE key='llm.query_rewrite_execution_v1'").fetchone()
            is None
        ):
            # 새 칸의 보편 기본값으로 마이그레이션된 기존 검색 단계만 이전 실행 정책으로 복원한다.
            conn.execute(
                "UPDATE llm_stage SET timeout=8,retries=0,thinking=0,response_format='json',"
                " max_tokens=CASE WHEN max_tokens=1024 THEN 256 ELSE max_tokens END"
                " WHERE stage=? AND timeout=600 AND retries=2 AND thinking IS NULL"
                " AND response_format IS NULL",
                (st.stage,),
            )
            conn.execute("INSERT INTO setting(key,value) VALUES('llm.query_rewrite_execution_v1','true')")
        if conn.execute("SELECT 1 FROM llm_stage WHERE stage = ?", (st.stage,)).fetchone() is None:
            save_stage(conn, st)


def gateway(settings: Settings) -> LlmGateway:
    return LlmGateway(WindowsCredentialStore(), settings.data_dir / "logs")


def okf_blob_text(conn: sqlite3.Connection, blob_hash: str) -> BlobText | None:
    """첨부 처리 결과를 메일 Markdown 형식으로 넘긴다(두 기능 모듈은 서로 import하지 않는다)."""
    got = conn.execute(
        "SELECT status, text_md, extractor FROM attachment_text WHERE blob_hash = ?", (blob_hash,)
    ).fetchone()
    if got is None:
        return None
    return BlobText(got["status"], got["text_md"], got["extractor"])


def interpretation_exists(conn: sqlite3.Connection, mid: int) -> bool:
    row = conn.execute(
        "SELECT COALESCE(m.sent_at, m.received_at, m.created_at) AS date FROM mail m"
        " JOIN mail_interpretation i ON i.mail_id = m.id WHERE m.id = ?",
        (mid,),
    ).fetchone()
    if row is None:
        return False
    data_dir = Path(conn.execute("PRAGMA database_list").fetchone()["file"]).parent
    return (data_dir / f"okf/ai/mails/{row['date'][:7]}/m-{mid:06d}.md").is_file()


def release_model(conn: sqlite3.Connection, stage: str) -> None:
    """단계의 모델이 로컬 Ollama에 있으면 GPU에서 내린다(`keep_alive: 0`)."""
    st = load_stage(conn, stage)
    unload(load_endpoint(conn, st.endpoint).base_url, st.model)


def pin_embedding(conn: sqlite3.Connection, model: str, dimension: int) -> None:
    """app 소유 설정 쓰기. 색인 트랜잭션에서 검사·초기 기록을 함께 한다."""
    saved = {
        r[0]: json.loads(r[1])
        for r in conn.execute(
            "SELECT key, value FROM setting WHERE key IN ('embedding.model', 'embedding.dim')"
        )
    }
    check_model(model, dimension, saved.get("embedding.model"), saved.get("embedding.dim"))
    for key, value in (("embedding.model", model), ("embedding.dim", dimension)):
        conn.execute("INSERT OR IGNORE INTO setting(key, value) VALUES (?,?)", (key, json.dumps(value)))


def release_ollama(conn: sqlite3.Connection) -> None:
    if not unload_all(load_endpoint(conn, LOCAL_ENDPOINT.name).base_url):
        raise RuntimeError("로컬 Ollama 모델을 모두 내리지 못했다")


def office_enabled(conn: sqlite3.Connection) -> bool:
    row = conn.execute("SELECT value FROM setting WHERE key=?", (OFFICE_SETTING,)).fetchone()
    return json.loads(row[0]) is True if row else any(installed().values())


def handlers(
    store: Store, settings: Settings, llm: LlmGateway | None, runtime: SearchRuntime | None = None
) -> Mapping[str, JobHandler]:
    """이벤트 구독 작업 묶음: 정규화 → 등재 판정 → 첨부 추출 → 메일 Markdown, 그리고 비전·요약."""
    configured = store.writer.execute("SELECT value FROM setting WHERE key='embedding.model'").fetchone()
    if runtime is not None:
        runtime.configure(store.writer)
        embedding = runtime.embedding
        lease = runtime.lease
    else:
        embedding = LocalEmbedding(json.loads(configured[0])) if configured else LocalEmbedding()
        monitor = GpuMonitor(
            store.data_dir, lambda user: embedding.model_name if user == "embedding" else None
        )
        lease = GpuLease(
            {"ollama": lambda: release_ollama(store.writer), "embedding": embedding.unload},
            checker=monitor.check,
        )

    def acquire_ollama(stage: str = LLM_STAGE) -> None:
        if llm is None:
            lease.acquire("ollama")
            return
        st = load_stage(store.writer, stage)
        if st.endpoint == "ollama":
            lease.acquire("ollama", st.model)

    def release_checked(conn: sqlite3.Connection, stage: str) -> None:
        remember_ollama(conn, load_stage(conn, stage).model)
        release_model(conn, stage)
        lease.forget_model("ollama")

    # 무거운 작업: 최근 메일 묶음의 파일·메일 해석 → 메일 Markdown → 검색 색인.
    return {
        NORMALIZE: NormalizeJob(store.blobs, batch_size=1),
        TRIAGE: TriageJob(
            gateway_classifier(
                llm,
                acquire_ollama,
                loaded=lambda conn: remember_ollama(conn, load_stage(conn, LLM_STAGE).model),
            )
            if llm is not None
            else None,
            batch_size=1,
        ),
        EXTRACT: ExtractJob(store.blobs, current_state, batch_size=1),
        OFFICE: OfficeJob(store.blobs, current_state, ComOfficeReader(), settings.data_dir, office_enabled),
        FILES: FilesJob(
            store.blobs,
            current_state,
            llm,
            release_checked,
            acquire=acquire_ollama,
            acquire_model=acquire_ollama,
            batch_size=1,
        ),
        MAILS: MailsJob(
            settings.data_dir / "okf",
            current_state,
            llm,
            release_checked,
            acquire=acquire_ollama,
            acquire_model=acquire_ollama,
            batch_size=1,
        ),
        RECENT: RecentJob(
            store.blobs,
            settings.data_dir / "okf",
            current_state,
            llm,
            release_checked,
            window=load_window(store.writer),
            acquire=acquire_ollama,
            acquire_model=acquire_ollama,
            batch_size=1,
        ),
        OKF_RENDER: OkfRenderJob(
            settings.data_dir / "okf",
            triage_state=current_state,
            blob_text=okf_blob_text,
            interpretation_exists=interpretation_exists,
            batch_size=1,
        ),
        INDEX: IndexJob(embedding, current_state, pin_embedding, lease, batch_size=1),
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
        last_sync_notice = conn.execute(
            "SELECT value FROM setting WHERE key='sync.last_notice_build'"
        ).fetchone()
        after = json.loads(last_sync_notice[0]) if last_sync_notice else 0
        night = conn.execute(
            "SELECT MAX(id) FROM build WHERE kind='nightly' AND state IN ('done','failed')"
        ).fetchone()[0]
        sync_failed = False
        if night and night > after:
            sync_failed = any(
                json.loads(row[0]).get("state") == "failed"
                for row in conn.execute(
                    "SELECT result FROM build_step WHERE build_id=? AND kind='app.outlook_sync'"
                    " AND result IS NOT NULL",
                    (night,),
                )
            )
            conn.execute(
                "INSERT INTO setting VALUES ('sync.last_notice_build',?)"
                " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (json.dumps(night),),
            )
    parts = []
    if open_count:
        parts.append(f"확인할 판단 요청 {open_count}개")
    if excluded:
        parts.append(f"자동 제외된 메일 {excluded}통")
    if sync_failed:
        parts.append("메일 동기화 실패")
    if parts:
        target = "decisions" if open_count else "excluded"
        toast(
            "이메일 매니저",
            ", ".join(parts),
            f"http://127.0.0.1:{settings.port}/#{target}",
        )
    return open_count, excluded
