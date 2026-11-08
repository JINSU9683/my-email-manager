"""첨부 처리 모듈이 소유한 표(데이터 모델 문서의 AI층 `attachment_text`·`image_text`·`attachment_summary`).

모두 원본 파일 해시 단위다. 수집 모듈의 `attachment`·`body_image`는 읽기만 한다. 다시 만들 수 있는 층이라
지우고 다시 돌려도 같은 결과가 나온다(비전 모델 출력은 다를 수 있다).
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
]
