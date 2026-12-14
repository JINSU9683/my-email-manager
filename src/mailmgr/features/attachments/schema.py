"""첨부의 규칙 추출 텍스트와 이미지 크기·장식 여부(정규화층).

이전 마이그레이션은 그대로 두고 v2에서 모델 결과를 정규화 표에서 분리한다.
"""

from __future__ import annotations

from mailmgr.core.store.db import Migration

ATTACHMENTS_MIGRATIONS = [
    Migration(
        namespace="attachments",
        version=1,
        sql="""
-- 첨부 문서 텍스트. needs_vision은 텍스트 층 없는 PDF(비전 모델 대기), vlm 추출기는 그 결과다.
CREATE TABLE attachment_text (
    blob_hash TEXT PRIMARY KEY,
    status TEXT NOT NULL
        CHECK (status IN ('done', 'empty', 'unsupported', 'failed', 'needs_vision', 'refused')),
    text_md TEXT NOT NULL DEFAULT '',
    extractor TEXT NOT NULL,
    extractor_version INTEGER NOT NULL,
    model TEXT,
    ai_run_id INTEGER REFERENCES ai_run(id),
    created_at TEXT NOT NULL
);
CREATE INDEX attachment_text_status ON attachment_text(status);

-- 본문 이미지·이미지 첨부. decorative는 비전 모델에 보내지 않는다.
CREATE TABLE image_text (
    blob_hash TEXT PRIMARY KEY,
    status TEXT NOT NULL
        CHECK (status IN ('pending', 'decorative', 'done', 'refused', 'failed', 'unsupported')),
    width INTEGER,
    height INTEGER,
    text_md TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    method TEXT CHECK (method IN ('vlm', 'ocr')),
    model TEXT,
    ai_run_id INTEGER REFERENCES ai_run(id),
    created_at TEXT NOT NULL
);
CREATE INDEX image_text_status ON image_text(status);

-- 긴 첨부 텍스트의 요약. failed는 다시 시도하지 않는다(사용자가 다시 시도할 수 있다).
CREATE TABLE attachment_summary (
    blob_hash TEXT PRIMARY KEY,
    status TEXT NOT NULL CHECK (status IN ('done', 'failed')),
    summary TEXT NOT NULL DEFAULT '',
    model TEXT,
    ai_run_id INTEGER REFERENCES ai_run(id),
    created_at TEXT NOT NULL
);
""",
    ),
    Migration(
        namespace="attachments",
        version=2,
        sql="""
ALTER TABLE image_text RENAME TO legacy_image_text;
DROP INDEX image_text_status;
CREATE TABLE image (
 blob_hash TEXT PRIMARY KEY,
 status TEXT NOT NULL CHECK (status IN ('ok', 'unsupported')),
 width INTEGER, height INTEGER,
 is_decorative INTEGER NOT NULL CHECK (is_decorative IN (0, 1))
);
INSERT INTO image SELECT blob_hash, CASE WHEN status = 'unsupported' THEN 'unsupported' ELSE 'ok' END,
 width, height, CASE WHEN status = 'decorative' THEN 1 ELSE 0 END FROM legacy_image_text;
ALTER TABLE attachment_summary RENAME TO legacy_attachment_summary;
ALTER TABLE attachment_text RENAME TO legacy_attachment_text;
DROP INDEX attachment_text_status;
CREATE TABLE attachment_text (
 blob_hash TEXT PRIMARY KEY,
 status TEXT NOT NULL CHECK (status IN ('done', 'empty', 'unsupported', 'failed', 'no_text_layer')),
 text_md TEXT NOT NULL DEFAULT '', extractor TEXT NOT NULL,
 extractor_version INTEGER NOT NULL, created_at TEXT NOT NULL
);
INSERT INTO attachment_text SELECT blob_hash,
 CASE WHEN extractor = 'vlm' OR status IN ('needs_vision', 'refused') THEN 'no_text_layer' ELSE status END,
 CASE WHEN extractor = 'vlm' THEN '' ELSE text_md END,
 CASE WHEN extractor = 'vlm' THEN 'pypdfium2' ELSE extractor END,
 extractor_version, created_at FROM legacy_attachment_text;
CREATE INDEX attachment_text_status ON attachment_text(status);
""",
    ),
    Migration(
        namespace="attachments",
        version=3,
        sql="""
ALTER TABLE attachment_text RENAME TO previous_attachment_text;
DROP INDEX attachment_text_status;
CREATE TABLE attachment_text (
 blob_hash TEXT PRIMARY KEY,
 status TEXT NOT NULL CHECK (status IN
 ('done','empty','unsupported','failed','no_text_layer','needs_office','protected')),
 text_md TEXT NOT NULL DEFAULT '', extractor TEXT NOT NULL,
 extractor_version INTEGER NOT NULL, created_at TEXT NOT NULL,
 detected_type TEXT NOT NULL DEFAULT 'unknown'
);
INSERT INTO attachment_text
 SELECT *, 'unknown' FROM previous_attachment_text;
DROP TABLE previous_attachment_text;
CREATE INDEX attachment_text_status ON attachment_text(status);
""",
    ),
    Migration(
        namespace="attachments",
        version=4,
        sql="""
CREATE TABLE doc_family (
 id INTEGER PRIMARY KEY,
 stem TEXT NOT NULL,
 ext_group TEXT NOT NULL,
 name TEXT NOT NULL
);
CREATE TABLE doc_version (
 blob_hash TEXT PRIMARY KEY,
 family_id INTEGER NOT NULL REFERENCES doc_family(id) ON DELETE CASCADE,
 label TEXT NOT NULL,
 ordinal INTEGER NOT NULL CHECK (ordinal >= 1),
 first_mail_id INTEGER NOT NULL,
 first_sent_at TEXT NOT NULL,
 is_latest INTEGER NOT NULL CHECK (is_latest IN (0, 1))
);
CREATE INDEX doc_version_family ON doc_version(family_id, ordinal);
""",
    ),
    Migration(
        namespace="attachments",
        version=5,
        sql="""
CREATE TABLE archive (
    blob_hash TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('ok', 'encrypted', 'partial', 'too_large', 'failed')),
    depth INTEGER NOT NULL DEFAULT 0,
    member_count INTEGER NOT NULL DEFAULT 0,
    opener_version INTEGER NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE archive_member (
    archive_hash TEXT NOT NULL REFERENCES archive(blob_hash) ON DELETE CASCADE,
    ordinal INTEGER NOT NULL,
    path TEXT NOT NULL,
    member_hash TEXT,
    size INTEGER,
    status TEXT NOT NULL
        CHECK (status IN ('ok', 'encrypted', 'too_large', 'failed', 'nested', 'not_selected')),
    PRIMARY KEY (archive_hash, ordinal)
);
CREATE INDEX archive_member_hash ON archive_member(member_hash);
CREATE VIEW content_archive_member AS
    SELECT
        a.mail_id,
        a.id AS attachment_id,
        m.archive_hash,
        m.ordinal,
        m.path,
        CASE
            WHEN COALESCE(a.filename, '') != '' THEN a.filename || '/' || m.path
            ELSE m.path
        END AS display_path,
        m.member_hash,
        m.size,
        m.status
    FROM content_attachment a
    JOIN archive_member m ON m.archive_hash = a.blob_hash
    WHERE a.is_inline = 0;
""",
    ),
]
