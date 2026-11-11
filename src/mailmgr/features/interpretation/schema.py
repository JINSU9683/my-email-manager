"""AI층 파일·메일 해석 표. 옛 AI 산출물은 새 지시문으로 다시 만들도록 비운다."""

from mailmgr.core.store.db import Migration

INTERPRETATION_MIGRATIONS = [
    Migration(
        namespace="interpretation",
        version=1,
        sql="""
CREATE TABLE image_text (
 blob_hash TEXT PRIMARY KEY,
 status TEXT NOT NULL CHECK (status IN ('done', 'refused', 'failed')),
 text_md TEXT NOT NULL DEFAULT '', description TEXT NOT NULL DEFAULT '',
 method TEXT NOT NULL DEFAULT 'vlm' CHECK (method IN ('vlm', 'ocr')),
 model TEXT, ai_run_id INTEGER REFERENCES ai_run(id), attempts INTEGER NOT NULL DEFAULT 1,
 created_at TEXT NOT NULL
);
CREATE TABLE attachment_interpretation (
 blob_hash TEXT PRIMARY KEY,
 status TEXT NOT NULL CHECK (status IN ('done', 'refused', 'failed')),
 description TEXT NOT NULL DEFAULT '', scan_text TEXT NOT NULL DEFAULT '',
 model TEXT, ai_run_id INTEGER REFERENCES ai_run(id), attempts INTEGER NOT NULL DEFAULT 1,
 scan_model TEXT,
 created_at TEXT NOT NULL
);
DROP TABLE legacy_image_text;
DROP TABLE legacy_attachment_summary;
DROP TABLE legacy_attachment_text;
CREATE TABLE mail_interpretation (
 mail_id INTEGER PRIMARY KEY REFERENCES mail(id) ON DELETE CASCADE,
 status TEXT NOT NULL CHECK (status IN ('done', 'failed')),
 summary TEXT NOT NULL CHECK (length(summary) <= 100),
 summary_method TEXT NOT NULL CHECK (summary_method IN ('llm', 'body', 'record_only')),
 input_hash TEXT NOT NULL, model TEXT, ai_run_id INTEGER REFERENCES ai_run(id)
);
CREATE TABLE file_relation (
 mail_id INTEGER NOT NULL REFERENCES mail(id) ON DELETE CASCADE,
 blob_hash TEXT NOT NULL, kind TEXT NOT NULL CHECK (kind IN ('image', 'attachment')),
 seq INTEGER NOT NULL, relation TEXT NOT NULL DEFAULT '',
 status TEXT NOT NULL CHECK (status IN ('done', 'failed')),
 PRIMARY KEY (mail_id, kind, seq)
);
""",
    )
]

# 스캔 비전과 첨부 설명을 별도 항목으로 이어 처리한다. 시간대가 끝나도 쪽을 다시 읽지 않는다.
INTERPRETATION_MIGRATIONS.append(
    Migration(
        namespace="interpretation",
        version=2,
        sql="""
CREATE TABLE scan_reading (
 blob_hash TEXT PRIMARY KEY,
 status TEXT NOT NULL CHECK (status IN ('done', 'refused', 'failed')),
 scan_text TEXT NOT NULL DEFAULT '', model TEXT,
 ai_run_id INTEGER REFERENCES ai_run(id), attempts INTEGER NOT NULL DEFAULT 1,
 created_at TEXT NOT NULL
);
""",
    )
)

INTERPRETATION_MIGRATIONS.append(
    Migration(
        "interpretation",
        3,
        """
CREATE TABLE image_summary (
 blob_hash TEXT PRIMARY KEY REFERENCES image_text(blob_hash) ON DELETE CASCADE,
 status TEXT NOT NULL CHECK(status IN ('done','failed','refused')),
 summary TEXT NOT NULL DEFAULT '' CHECK(length(summary)<=100),
 model TEXT, ai_run_id INTEGER REFERENCES ai_run(id),
 attempts INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL
);
""",
    )
)
