"""조립: 저장소 열기·마이그레이션, 기본 LLM 설정, 작업 처리기 묶음. 기능 모듈을 서로 잇는 곳은 여기뿐이다."""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Callable, Mapping
from contextlib import closing
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from weakref import WeakKeyDictionary

from mailmgr.app.config import Settings
from mailmgr.app.config_export import export_legacy
from mailmgr.app.gpu import remember_ollama
from mailmgr.app.interpretation import load_parallel, load_schedule
from mailmgr.app.people_api import load_people_settings
from mailmgr.app.schema import APP_MIGRATIONS
from mailmgr.app.search_runtime import SearchRuntime
from mailmgr.app.viewer_settings import viewer_settings
from mailmgr.core.config import ConfigStore, config_store, default_config_store
from mailmgr.core.config.profile import load_profile
from mailmgr.core.config.start_date import load_cutoff
from mailmgr.core.embedding import check_model
from mailmgr.core.file_skip import skip_rule
from mailmgr.core.jobs import JobHandler
from mailmgr.core.llm import (
    LLM_MIGRATIONS,
    Endpoint,
    EndpointKind,
    LlmGateway,
    WindowsCredentialStore,
    load_endpoint,
    load_stage,
)
from mailmgr.core.store import CORE_MIGRATIONS, Store
from mailmgr.features.attachments.adapters.office_com import ComOfficeReader, installed
from mailmgr.features.attachments.lineage import LINEAGE, LineageJob
from mailmgr.features.attachments.office import OFFICE, OFFICE_SETTING, OfficeJob
from mailmgr.features.attachments.schema import ATTACHMENTS_MIGRATIONS
from mailmgr.features.attachments.service import (
    EXTRACT,
    ExtractJob,
    recompute_archive_selections,
)
from mailmgr.features.ingestion.normalize import NORMALIZE, NormalizeJob
from mailmgr.features.ingestion.okf import OKF_RENDER, BlobText, OkfRenderJob
from mailmgr.features.ingestion.read import MailReader
from mailmgr.features.ingestion.schema import INGESTION_MIGRATIONS
from mailmgr.features.interpretation.adapters.ollama import unload
from mailmgr.features.interpretation.okf import ThreadCardWriter
from mailmgr.features.interpretation.person_cards import PERSON_CARDS, PersonCardsJob
from mailmgr.features.interpretation.recent import RECENT, RecentJob
from mailmgr.features.interpretation.schema import INTERPRETATION_MIGRATIONS
from mailmgr.features.interpretation.service import (
    FILES,
    MAILS,
    FilesJob,
    MailsJob,
)
from mailmgr.features.interpretation.signatures import SIGNATURES, SignaturesJob
from mailmgr.features.interpretation.thread_cards import CARDS, ThreadCardsJob
from mailmgr.features.qa.schema import CHAT_DB_FILE, CHAT_MIGRATIONS, QA_EVAL_MIGRATIONS
from mailmgr.features.qa.store import move_from_mail_db, sync_purges
from mailmgr.features.search.schema import SEARCH_EVAL_MIGRATIONS, SEARCH_MIGRATIONS
from mailmgr.features.search.service import INDEX, IndexJob, chunk_text
from mailmgr.features.triage.adapters.toast import show_toast
from mailmgr.features.triage.mailbox import owner_identity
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
EVAL_DB_FILE = "eval.db"
EVAL_MIGRATIONS = [*QA_EVAL_MIGRATIONS, *SEARCH_EVAL_MIGRATIONS]

LOCAL_ENDPOINT = Endpoint(
    name="ollama",
    kind=EndpointKind.OPENAI,
    base_url="http://127.0.0.1:11434",
)
LAST_NOTICE = "last_notified_at"
_standalone_runtimes: WeakKeyDictionary[Store, SearchRuntime] = WeakKeyDictionary()


def viewer_services(
    store: Store,
) -> tuple[Viewer, Callable[[int, int], dict[str, object]], Callable[[], None]]:
    """요청별 읽기 연결과 기능 간 조회 함수를 연결한다."""
    conn = store.reader()

    def summary(mid: int) -> str | None:
        row = conn.execute(
            "SELECT summary FROM mail_interpretation WHERE mail_id=? AND status='done'", (mid,)
        ).fetchone()
        return str(row[0]) if row else None

    def file_summary(blob_hash: str) -> str | None:
        row = conn.execute(
            "SELECT summary FROM image_summary WHERE blob_hash=? AND status='done'", (blob_hash,)
        ).fetchone()
        return str(row[0]) if row else None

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
            arc_ref = (
                conn.execute(
                    "SELECT attachment_id FROM content_archive_member"
                    " WHERE mail_id=? AND member_hash=? AND status='ok'"
                    " ORDER BY attachment_id, ordinal LIMIT 1",
                    (mid, row["owner_key"]),
                ).fetchone()
                if ref is None
                else None
            )
            image = conn.execute(
                "SELECT 1 FROM body_image WHERE mail_id=? AND blob_hash=?", (mid, row["owner_key"])
            ).fetchone()
            if ref is None and arc_ref is None and image is None:
                raise KeyError(cid)
            attachment_id = ref[0] if ref else (arc_ref[0] if arc_ref else None)
        rule = skip_rule(store.config)
        text = chunk_text(conn, cid, skip=rule) if rule.extensions else chunk_text(conn, cid)
        return {
            "text": text,
            "part": row["part"],
            "attachment_id": attachment_id,
            "blob_hash": row["owner_key"] if row["owner_kind"] != "mail" else None,
        }

    return (
        Viewer(
            MailReader(conn, store.blobs, current_state),
            store.data_dir / "okf",
            summary,
            block_external_images=viewer_settings(store.config)["block_external_images"],
            file_summary=file_summary,
        ),
        evidence,
        conn.close,
    )


def open_chat_store(data_dir: Path, config_dir: Path | None = None) -> Store:
    store = Store(data_dir, db_file=CHAT_DB_FILE, config=_config(config_dir))
    try:
        store.migrate(CHAT_MIGRATIONS)
        return store
    except BaseException:
        store.close()
        raise


def open_eval_store(data_dir: Path, config_dir: Path | None = None) -> Store:
    store = Store(data_dir, db_file=EVAL_DB_FILE, config=_config(config_dir))
    try:
        store.migrate(EVAL_MIGRATIONS)
        return store
    except BaseException:
        store.close()
        raise


def _config(config_dir: Path | None) -> ConfigStore:
    return config_store(config_dir) if config_dir is not None else default_config_store()


def follow_chat_purges(mail_store: Store, chat_store: Store) -> None:
    """쓰기 스레드에 삭제 사건 구독을 연결하고, 닫을 때 chat 연결도 닫는다."""

    def after_commit(conn: sqlite3.Connection) -> None:
        try:
            sync_purges(chat_store.writer, conn)
        except sqlite3.Error:
            # 메일 묶음은 이미 커밋됐다. 다음 커밋·서버 시작·질문 시작에서 남은 사건을 다시 읽는다.
            logging.getLogger(__name__).warning("qa_purge_sync_pending")

    mail_store.on_commit(after_commit)
    mail_store.on_close(chat_store.close)


def open_store(data_dir: Path, config_dir: Path | None = None) -> Store:
    config = _config(config_dir)
    store = Store(data_dir, config=config)
    chat = None
    try:
        store.migrate(MIGRATIONS)
        chat = open_chat_store(data_dir, config.config_dir)
        with closing(open_eval_store(data_dir, config.config_dir)) as evaluation:
            move_from_mail_db(chat, evaluation, store)
        sync_purges(chat.writer, store.writer)
        export_legacy(store.writer, config)
        follow_chat_purges(store, chat)
        return store
    except BaseException:
        if chat is not None:
            chat.close()
        store.close()
        raise


def gateway(settings: Settings) -> LlmGateway:
    return LlmGateway(WindowsCredentialStore(), config=config_store(settings.config_dir))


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


def thread_card_exists(conn: sqlite3.Connection, thread_id: int) -> bool:
    data_dir = Path(conn.execute("PRAGMA database_list").fetchone()["file"]).parent
    return ThreadCardWriter(conn, data_dir / "okf", current_state).exists(thread_id)


def release_model(conn: sqlite3.Connection, stage: str, config: ConfigStore | None = None) -> None:
    """단계의 모델이 로컬 Ollama에 있으면 GPU에서 내린다(`keep_alive: 0`)."""
    st = load_stage(config or default_config_store(), stage)
    unload(load_endpoint(config or default_config_store(), st.endpoint).base_url, st.model)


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


def office_enabled(config: ConfigStore) -> bool:
    value = config.get(OFFICE_SETTING)
    return value if value is not None else any(installed().values())


def handlers(
    store: Store, settings: Settings, llm: LlmGateway | None, runtime: SearchRuntime | None = None
) -> Mapping[str, JobHandler]:
    """이벤트 구독 작업 묶음: 정규화 → 등재 판정 → 첨부 추출 → 메일 Markdown, 그리고 비전·요약."""
    office_snapshot = office_enabled(store.config)
    previous_office = store.writer.execute(
        "SELECT value FROM setting WHERE key='office.last_enabled'"
    ).fetchone()
    if office_snapshot and (previous_office is None or json.loads(previous_office[0]) is not True):
        # 비활성 상태에서 건너뛴 문서는 다음 작업 시작 때 다시 대상으로 삼는다.
        store.writer.execute("DELETE FROM job_mail_done WHERE stage='attachments.office'")
    store.writer.execute(
        "INSERT INTO setting VALUES('office.last_enabled',?)"
        " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (json.dumps(office_snapshot),),
    )
    skip_snapshot = skip_rule(store.config)
    previous_skip_row = store.writer.execute(
        "SELECT value FROM setting WHERE key='attachments.skip_last'"
    ).fetchone()
    previous_skip = set(json.loads(previous_skip_row[0])) if previous_skip_row else set()
    selection_changed = (
        recompute_archive_selections(store.writer, skip_snapshot)
        if previous_skip != skip_snapshot.extensions
        else 0
    )
    if previous_skip - skip_snapshot.extensions or selection_changed:
        # 다시 허용된 확장자나 압축 안 파일 선택 변화가 있으면 추출·Office 대기를 다시 연다.
        store.writer.execute(
            "DELETE FROM job_mail_done WHERE stage IN ('attachments.extract', 'attachments.office')"
        )
    if previous_skip - skip_snapshot.extensions:
        # 다시 허용된 압축 확장자가 있을 수 있으므로 기존 unsupported 압축 검사를 한 번 더 연다.
        store.writer.execute("DELETE FROM setting WHERE key='archive.backfill_opener_version'")
    if previous_skip != skip_snapshot.extensions:
        # 거르기 설정이 바뀌면 색인과 OKF 문서가 새 설정을 반영하게 대기를 연다.
        store.writer.execute("DELETE FROM job_mail_done WHERE stage IN ('search.index', 'ingestion.okf')")
    store.writer.execute(
        "INSERT INTO setting VALUES('attachments.skip_last',?)"
        " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (json.dumps(sorted(skip_snapshot.extensions)),),
    )
    if runtime is None:
        runtime = _standalone_runtimes.get(store)
        if runtime is None:
            runtime = SearchRuntime(settings)
            _standalone_runtimes[store] = runtime
            store.on_close(runtime.close)
        runtime.bind_tokenizer()
    runtime.configure(store.writer)
    embedding = runtime.index_embedding
    lease = runtime.lease

    def acquire_ollama(stage: str = LLM_STAGE) -> None:
        if llm is None:
            lease.acquire("ollama")
            return
        st = load_stage(store.config, stage)
        if st.endpoint == "ollama":
            lease.acquire("ollama", st.model)

    def remember_loaded(conn: sqlite3.Connection, stage: str) -> None:
        st = load_stage(store.config, stage)
        # 외부 연결의 단계는 Ollama에 물을 것이 없다. 꺼진 Ollama에 물으면 요청마다 2초를 기다린다.
        if st.endpoint == "ollama":
            remember_ollama(conn, st.model, config=store.config)

    def release_checked(conn: sqlite3.Connection, stage: str) -> None:
        remember_loaded(conn, stage)
        release_model(conn, stage, store.config)
        lease.forget_model("ollama")

    schedule = load_schedule(store.config)
    return {
        NORMALIZE: NormalizeJob(
            store.blobs,
            batch_size=1,
            signature_anchors=tuple(store.config.get("ingestion.signature_anchors", ())),
        ),
        TRIAGE: TriageJob(
            gateway_classifier(
                llm,
                acquire_ollama,
                loaded=lambda conn: remember_loaded(conn, LLM_STAGE),
            )
            if llm is not None
            else None,
            batch_size=1,
            config=store.config,
            parallel=lambda: load_parallel(store.config),
        ),
        EXTRACT: ExtractJob(store.blobs, current_state, batch_size=1, skip=skip_snapshot),
        LINEAGE: LineageJob(current_state),
        OFFICE: OfficeJob(
            store.blobs,
            current_state,
            ComOfficeReader(),
            settings.data_dir,
            lambda _conn: office_snapshot,
            skip=skip_snapshot,
        ),
        FILES: FilesJob(
            store.blobs,
            current_state,
            llm,
            release_checked,
            acquire=acquire_ollama,
            acquire_model=acquire_ollama,
            batch_size=1,
            skip=skip_snapshot,
        ),
        MAILS: MailsJob(
            settings.data_dir / "okf",
            current_state,
            llm,
            release_checked,
            acquire=acquire_ollama,
            acquire_model=acquire_ollama,
            batch_size=1,
            skip=skip_snapshot,
        ),
        CARDS: ThreadCardsJob(
            settings.data_dir / "okf",
            current_state,
            llm,
            release_checked,
            owners=lambda conn: owner_identity(conn, store.config).addresses,
            acquire=acquire_ollama,
            acquire_model=acquire_ollama,
            skip=skip_snapshot,
        ),
        RECENT: RecentJob(
            store.blobs,
            settings.data_dir / "okf",
            current_state,
            llm,
            release_checked,
            window=schedule,
            acquire=acquire_ollama,
            acquire_model=acquire_ollama,
            batch_size=1,
            owners=lambda conn: owner_identity(conn, store.config).addresses,
            parallel=lambda: load_parallel(store.config),
            cutoff=partial(load_cutoff, store.config),
            skip=skip_snapshot,
        ),
        SIGNATURES: SignaturesJob(
            llm,
            release_checked,
            window=schedule,
            acquire_model=acquire_ollama,
        ),
        PERSON_CARDS: PersonCardsJob(
            llm,
            release_checked,
            owners=lambda: load_profile(store.config).addresses,
            min_direct=lambda: load_people_settings(store.config).detail_min_direct,
            input_chars=lambda: load_people_settings(store.config).input_chars,
            cutoff=partial(load_cutoff, store.config),
            window=schedule,
            acquire_model=acquire_ollama,
        ),
        OKF_RENDER: OkfRenderJob(
            settings.data_dir / "okf",
            triage_state=current_state,
            blob_text=okf_blob_text,
            interpretation_exists=interpretation_exists,
            thread_card_exists=thread_card_exists,
            batch_size=1,
            skip=skip_snapshot,
        ),
        INDEX: IndexJob(embedding, current_state, pin_embedding, lease, batch_size=1, skip=skip_snapshot),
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
            "SELECT id,state FROM build WHERE kind='nightly' AND state IN ('done','failed','cancelled')"
            " ORDER BY id DESC LIMIT 1"
        ).fetchone()
        sync_failed = False
        if night and night["id"] > after:
            # 취소는 오류 알림 대상이 아니며 이전 야간 실행의 실패도 다시 알리지 않는다.
            sync_failed = night["state"] != "cancelled" and any(
                json.loads(row[0]).get("state") == "failed"
                for row in conn.execute(
                    "SELECT result FROM build_step WHERE build_id=? AND kind='app.outlook_sync'"
                    " AND result IS NOT NULL",
                    (night["id"],),
                )
            )
            conn.execute(
                "INSERT INTO setting VALUES ('sync.last_notice_build',?)"
                " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (json.dumps(night["id"]),),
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
