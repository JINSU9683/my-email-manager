"""공용 핵심이 소유한 표(docs/design-docs/data-model-design.md의 "작업과 이벤트", 완전 삭제 흔적)."""

from __future__ import annotations

from mailmgr.core.store.db import Migration

CORE_MIGRATIONS = [
    Migration(
        namespace="core",
        version=1,
        sql="""
CREATE TABLE job (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,
    params TEXT NOT NULL DEFAULT '{}',
    state TEXT NOT NULL CHECK (state IN ('queued', 'running', 'paused', 'done', 'failed')),
    pause_requested INTEGER NOT NULL DEFAULT 0,
    progress_done INTEGER NOT NULL DEFAULT 0,
    progress_total INTEGER,
    error TEXT,
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT
);
CREATE INDEX job_state ON job(state);

CREATE TABLE job_checkpoint (
    job_id INTEGER PRIMARY KEY REFERENCES job(id) ON DELETE CASCADE,
    cursor TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE job_failure (
    id INTEGER PRIMARY KEY,
    job_id INTEGER NOT NULL REFERENCES job(id) ON DELETE CASCADE,
    stage TEXT NOT NULL,
    item_ref TEXT NOT NULL,
    error TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 1,
    last_at TEXT NOT NULL,
    resolved INTEGER NOT NULL DEFAULT 0,
    UNIQUE (job_id, stage, item_ref)
);

CREATE TABLE event (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    type TEXT NOT NULL,
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE event_cursor (
    subscriber TEXT PRIMARY KEY,
    last_event_id INTEGER NOT NULL
);

CREATE TABLE purge_tombstone (
    id INTEGER PRIMARY KEY,
    search_key TEXT,
    internet_message_id TEXT,
    purged_at TEXT NOT NULL
);
CREATE INDEX purge_tombstone_search_key ON purge_tombstone(search_key);
CREATE INDEX purge_tombstone_message_id ON purge_tombstone(internet_message_id);
""",
    ),
    Migration(
        namespace="core",
        version=2,
        sql="CREATE INDEX event_type_id ON event(type,id);",
    ),
    Migration(
        "core",
        3,
        """
CREATE TABLE event_mail_revision (
 mail_id INTEGER NOT NULL, type TEXT NOT NULL, event_id INTEGER NOT NULL,
 PRIMARY KEY(mail_id,type)
);
INSERT INTO event_mail_revision
 SELECT CAST(json_extract(payload,'$.mail_id') AS INTEGER),type,MAX(id) FROM event
 WHERE json_extract(payload,'$.mail_id') IS NOT NULL GROUP BY 1,2;
CREATE TRIGGER event_mail_revision_insert AFTER INSERT ON event
WHEN json_extract(NEW.payload,'$.mail_id') IS NOT NULL
BEGIN
 INSERT INTO event_mail_revision
 VALUES(CAST(json_extract(NEW.payload,'$.mail_id') AS INTEGER),NEW.type,NEW.id)
 ON CONFLICT(mail_id,type) DO UPDATE SET event_id=excluded.event_id;
END;
CREATE TABLE job_mail_done (
 stage TEXT NOT NULL, mail_id INTEGER NOT NULL, version TEXT NOT NULL, revision INTEGER NOT NULL,
 PRIMARY KEY(stage,mail_id)
);
""",
    ),
]
