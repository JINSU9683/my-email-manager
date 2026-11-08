"""사용자 설정 표는 조립 계층에서만 쓴다."""

from mailmgr.core.store import Migration

APP_MIGRATIONS = [Migration("app", 1, "CREATE TABLE setting (key TEXT PRIMARY KEY, value TEXT NOT NULL);")]

APP_MIGRATIONS.append(
    Migration(
        "app",
        2,
        """
CREATE TABLE build (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL CHECK(kind IN ('initial','pst_add','retry','rebuild_index')),
    state TEXT NOT NULL CHECK(state IN ('queued','running','paused','done','failed')),
    params TEXT NOT NULL DEFAULT '{}',
    prepared INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    finished_at TEXT,
    error TEXT
);
CREATE TABLE build_step (
    id INTEGER PRIMARY KEY,
    build_id INTEGER NOT NULL REFERENCES build(id),
    seq INTEGER NOT NULL,
    kind TEXT NOT NULL,
    params TEXT NOT NULL,
    job_id INTEGER REFERENCES job(id),
    UNIQUE(build_id, seq)
);
CREATE INDEX build_queue ON build(state, id);
""",
    )
)
