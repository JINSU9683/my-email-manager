"""수집 모듈이 소유한 표(데이터 모델 문서의 원본층·정규화층)."""

from __future__ import annotations

from mailmgr.core.store.db import Migration
from mailmgr.features.ingestion.contacts import backfill_signature_first_at
from mailmgr.features.ingestion.signature_images import backfill_signature_images

INGESTION_MIGRATIONS = [
    Migration(
        namespace="ingestion",
        version=1,
        sql="""
CREATE TABLE source (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('pst', 'outlook')),
    path TEXT,
    store_record_key TEXT,
    display_name TEXT,
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'pending_locked', 'unregistered')),
    file_size INTEGER,
    file_mtime TEXT,
    last_scan_at TEXT,
    UNIQUE (kind, store_record_key)
);

CREATE TABLE folder (
    id INTEGER PRIMARY KEY,
    source_id INTEGER NOT NULL REFERENCES source(id),
    path TEXT NOT NULL,
    folder_key TEXT NOT NULL,               -- PST 폴더 NID 또는 Outlook 폴더 EntryID
    watched INTEGER NOT NULL DEFAULT 1,
    last_sync_utc TEXT,
    UNIQUE (source_id, folder_key)
);

CREATE TABLE raw_object (
    id INTEGER PRIMARY KEY,
    blob_hash TEXT NOT NULL UNIQUE,
    format TEXT NOT NULL CHECK (format IN ('msg', 'pst_props')),
    size INTEGER NOT NULL,
    captured_at TEXT NOT NULL
);

CREATE TABLE mail (
    id INTEGER PRIMARY KEY,
    search_key TEXT,
    internet_message_id TEXT,
    fallback_key TEXT,
    canonical_raw_id INTEGER REFERENCES raw_object(id),
    subject TEXT,
    sender_name TEXT,
    sender_address TEXT,
    sent_at TEXT,
    received_at TEXT,
    conversation_index TEXT,
    conversation_topic TEXT,
    in_reply_to TEXT,
    references_header TEXT,
    message_class TEXT,
    is_restored INTEGER NOT NULL DEFAULT 0,
    embedded_in_attachment_id INTEGER REFERENCES attachment(id),
    restored_key TEXT UNIQUE,               -- 복원된 메일: 머리 블록과 본문으로 만든 키
    created_at TEXT NOT NULL
);
CREATE INDEX mail_search_key ON mail(search_key);
CREATE INDEX mail_message_id ON mail(internet_message_id);
CREATE INDEX mail_fallback_key ON mail(fallback_key);
CREATE INDEX mail_conversation_index ON mail(conversation_index);
CREATE INDEX mail_sender_sent ON mail(sender_address, sent_at);

CREATE TABLE mail_copy (
    id INTEGER PRIMARY KEY,
    mail_id INTEGER NOT NULL REFERENCES mail(id),
    source_id INTEGER NOT NULL REFERENCES source(id),
    folder_id INTEGER REFERENCES folder(id),
    copy_key TEXT NOT NULL,                 -- 같은 원천 안의 사본 키: PST NID 또는 EntryID(16진)
    nid INTEGER,
    entry_id TEXT,
    raw_id INTEGER REFERENCES raw_object(id),
    match_basis TEXT NOT NULL CHECK (match_basis IN ('new', 'search_key', 'message_id', 'fallback')),
    last_modified_utc TEXT,
    status TEXT NOT NULL DEFAULT 'present'
        CHECK (status IN ('present', 'removed_from_mailbox', 'source_unregistered')),
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    last_seen_scan INTEGER,                 -- 이 사본을 마지막으로 본 수집 작업 번호
    read INTEGER,
    flag_status INTEGER,
    categories TEXT,
    UNIQUE (source_id, copy_key)
);
CREATE INDEX mail_copy_mail ON mail_copy(mail_id);

CREATE TABLE recipient (
    id INTEGER PRIMARY KEY,
    mail_id INTEGER NOT NULL REFERENCES mail(id),
    seq INTEGER NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('to', 'cc', 'bcc')),
    name TEXT,
    address TEXT
);
CREATE INDEX recipient_mail ON recipient(mail_id);

CREATE TABLE attachment (
    id INTEGER PRIMARY KEY,
    mail_id INTEGER NOT NULL REFERENCES mail(id),
    ordinal INTEGER NOT NULL,
    filename TEXT,
    mime TEXT,
    content_id TEXT,
    size INTEGER,
    blob_hash TEXT,
    method TEXT NOT NULL CHECK (method IN ('file', 'embedded_msg', 'ole')),
    is_inline INTEGER NOT NULL DEFAULT 0,
    UNIQUE (mail_id, ordinal)
);

-- 정규화층 --------------------------------------------------------------------------------

CREATE TABLE thread (
    id INTEGER PRIMARY KEY,
    conversation_key TEXT,
    title TEXT,
    first_at TEXT,
    last_at TEXT,
    derived_from_thread_id INTEGER REFERENCES thread(id),
    derived_from_mail_id INTEGER REFERENCES mail(id)
);
CREATE INDEX thread_conversation_key ON thread(conversation_key);

CREATE TABLE thread_member (
    mail_id INTEGER PRIMARY KEY REFERENCES mail(id),
    thread_id INTEGER NOT NULL REFERENCES thread(id),
    parent_mail_id INTEGER REFERENCES mail(id),
    link_basis TEXT NOT NULL
        CHECK (link_basis IN ('new', 'conversation_index', 'in_reply_to', 'references', 'root', 'quote')),
    depth INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX thread_member_thread ON thread_member(thread_id);
CREATE INDEX thread_member_parent ON thread_member(parent_mail_id);

CREATE TABLE mail_body (
    mail_id INTEGER PRIMARY KEY REFERENCES mail(id),
    body_source TEXT NOT NULL CHECK (body_source IN ('html', 'rtf_html', 'rtf_text', 'rtf_pure', 'plain',
    'none', 'quote')),
    new_body_md TEXT NOT NULL,
    normalizer_version INTEGER NOT NULL
);

CREATE TABLE body_block (
    id INTEGER PRIMARY KEY,
    mail_id INTEGER NOT NULL REFERENCES mail(id),
    seq INTEGER NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('new', 'quote')),
    text_md TEXT NOT NULL,
    quoted_mail_id INTEGER REFERENCES mail(id),
    quote_header TEXT,
    UNIQUE (mail_id, seq)
);

CREATE TABLE body_image (
    mail_id INTEGER NOT NULL REFERENCES mail(id),
    seq INTEGER NOT NULL,
    blob_hash TEXT NOT NULL,
    origin TEXT NOT NULL CHECK (origin IN ('cid', 'rtf_pict', 'attachment')),
    PRIMARY KEY (mail_id, seq)
);

CREATE TABLE subject_hint (
    thread_id INTEGER NOT NULL REFERENCES thread(id),
    candidate_thread_id INTEGER NOT NULL REFERENCES thread(id),
    score REAL NOT NULL,
    PRIMARY KEY (thread_id, candidate_thread_id)
);
""",
    ),
    Migration(
        namespace="ingestion",
        version=2,
        sql="""
-- 전송 헤더의 자동 발송 표시(등재 판정이 읽는다). 정규화할 때마다 다시 쓴다.
CREATE TABLE mail_marker (
    mail_id INTEGER NOT NULL REFERENCES mail(id),
    marker TEXT NOT NULL,
    PRIMARY KEY (mail_id, marker)
);
""",
    ),
    Migration(
        namespace="ingestion",
        version=3,
        sql="ALTER TABLE mail_body ADD COLUMN signature_md TEXT NOT NULL DEFAULT '';",
    ),
    Migration(
        namespace="ingestion",
        version=4,
        sql="""
-- CHECK 변경은 표를 재구성한다. mail_copy를 참조하는 표는 없으며 외래 키 검사를 유지한다.
CREATE TABLE mail_copy_offline (
    id INTEGER PRIMARY KEY,
    mail_id INTEGER NOT NULL REFERENCES mail(id),
    source_id INTEGER NOT NULL REFERENCES source(id),
    folder_id INTEGER REFERENCES folder(id),
    copy_key TEXT NOT NULL,
    nid INTEGER,
    entry_id TEXT,
    raw_id INTEGER REFERENCES raw_object(id),
    match_basis TEXT NOT NULL CHECK (match_basis IN ('new', 'search_key', 'message_id', 'fallback')),
    last_modified_utc TEXT,
    status TEXT NOT NULL DEFAULT 'present'
        CHECK (status IN ('present', 'removed_from_mailbox', 'outside_offline_window',
                         'source_unregistered')),
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    last_seen_scan INTEGER,
    read INTEGER,
    flag_status INTEGER,
    categories TEXT,
    UNIQUE (source_id, copy_key)
);
INSERT INTO mail_copy_offline SELECT * FROM mail_copy;
DROP TABLE mail_copy;
ALTER TABLE mail_copy_offline RENAME TO mail_copy;
CREATE INDEX mail_copy_mail ON mail_copy(mail_id);
""",
    ),
]

INGESTION_MIGRATIONS.append(
    Migration(
        namespace="ingestion",
        version=5,
        sql="""
ALTER TABLE mail ADD COLUMN captured_event_id INTEGER NOT NULL DEFAULT 0;
ALTER TABLE mail ADD COLUMN normalization_attempted_event_id INTEGER NOT NULL DEFAULT 0;
WITH revisions AS (
    SELECT CAST(json_extract(payload,'$.mail_id') AS INTEGER) AS mail_id,MAX(id) AS event_id
    FROM event WHERE type='mail.captured' GROUP BY mail_id
)

UPDATE mail SET captured_event_id=revisions.event_id
FROM revisions WHERE mail.id=revisions.mail_id;
UPDATE mail SET normalization_attempted_event_id=captured_event_id
WHERE captured_event_id<=COALESCE(
    (SELECT last_event_id FROM event_cursor WHERE subscriber='ingestion.normalize'),0);
-- 물결과 일반 사건 경로가 동일한 원본 변경 번호를 사용한다.
CREATE TRIGGER ingestion_capture_revision AFTER INSERT ON event
WHEN NEW.type='mail.captured'
BEGIN
    UPDATE mail SET captured_event_id=NEW.id
    WHERE id=CAST(json_extract(NEW.payload,'$.mail_id') AS INTEGER);
END;
CREATE INDEX mail_recent ON mail(COALESCE(received_at,sent_at) DESC,id DESC);
""",
    )
)

INGESTION_MIGRATIONS.append(
    Migration(
        "ingestion",
        6,
        """
CREATE INDEX attachment_blob_mail ON attachment(blob_hash,mail_id);
CREATE INDEX body_image_blob_mail ON body_image(blob_hash,mail_id);
""",
    )
)

INGESTION_MIGRATIONS.append(
    Migration(
        "ingestion",
        7,
        """
-- 메일함의 정렬식과 사본 필터에 맞춘 읽기 인덱스. 스레드 시각은 질의에서 계산한다.
CREATE INDEX mail_mailbox_recent ON mail(COALESCE(received_at,sent_at,'') DESC,id DESC);
CREATE INDEX mail_copy_folder_mail ON mail_copy(folder_id,mail_id);
""",
    )
)

INGESTION_MIGRATIONS.append(
    Migration(
        "ingestion",
        8,
        """
-- 주소록(2026-11-28, 설계: design-docs/address-book-design.md). 정규화할 때 갱신하고 기존 메일은
-- NormalizeJob 첫 묶음이 한 번 채운다. 서명은 그 주소가 보낸 메일의 자기 서명만, 서명 글 해시마다 한 줄.
CREATE TABLE contact (
 id INTEGER PRIMARY KEY,
 address TEXT UNIQUE NOT NULL,
 names TEXT NOT NULL DEFAULT '[]'
);
CREATE TABLE contact_signature (
 address TEXT NOT NULL,
 sig_hash TEXT NOT NULL,
 signature TEXT NOT NULL,
 last_at TEXT,
 mail_id INTEGER NOT NULL REFERENCES mail(id) ON DELETE CASCADE,
 PRIMARY KEY (address, sig_hash)
);
CREATE INDEX contact_signature_hash ON contact_signature(sig_hash);
CREATE INDEX contact_signature_mail ON contact_signature(mail_id);
CREATE INDEX mail_sender_lower ON mail(lower(sender_address));
CREATE INDEX recipient_address_lower ON recipient(lower(address));
""",
    )
)

INGESTION_MIGRATIONS.append(
    Migration(
        "ingestion",
        9,
        """
CREATE TABLE thread_origin (
    mail_id INTEGER PRIMARY KEY REFERENCES mail(id) ON DELETE CASCADE,
    thread_id INTEGER NOT NULL,
    derived_from_mail_id INTEGER REFERENCES mail(id) ON DELETE SET NULL
);
CREATE INDEX thread_origin_thread ON thread_origin(thread_id);
CREATE TABLE thread_merge (
    id INTEGER PRIMARY KEY,
    source_id INTEGER NOT NULL,
    representative_id INTEGER NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('pending','approved','rejected','undone')),
    basis TEXT NOT NULL,
    evidence_count INTEGER NOT NULL DEFAULT 0,
    duplicate_count INTEGER NOT NULL DEFAULT 0,
    changed_at TEXT NOT NULL,
    CHECK (source_id <> representative_id),
    UNIQUE (source_id, representative_id)
);
CREATE INDEX thread_merge_source ON thread_merge(source_id, state);
CREATE UNIQUE INDEX thread_merge_active_source ON thread_merge(source_id) WHERE state='approved';
CREATE TABLE thread_merge_history (
    id INTEGER PRIMARY KEY,
    merge_id INTEGER NOT NULL REFERENCES thread_merge(id) ON DELETE CASCADE,
    state TEXT NOT NULL,
    changed_at TEXT NOT NULL
);
CREATE TRIGGER thread_merge_insert_history AFTER INSERT ON thread_merge
BEGIN
    INSERT INTO thread_merge_history(merge_id,state,changed_at) VALUES (new.id,new.state,new.changed_at);
END;
CREATE TRIGGER thread_merge_update_history AFTER UPDATE OF state ON thread_merge
WHEN old.state<>new.state
BEGIN
    INSERT INTO thread_merge_history(merge_id,state,changed_at) VALUES (new.id,new.state,new.changed_at);
END;
CREATE TABLE merged_restoration (
    mail_id INTEGER PRIMARY KEY,
    merge_id INTEGER NOT NULL REFERENCES thread_merge(id),
    replacement_id INTEGER NOT NULL,
    restored_key TEXT,
    snapshot TEXT NOT NULL
);
CREATE INDEX merged_restoration_key ON merged_restoration(restored_key);
""",
    )
)

INGESTION_MIGRATIONS.append(
    Migration(
        "ingestion",
        10,
        """
-- 원본에도 머리가 없는 인용(서명 경계의 머리 없는 인용, 2026-12-06 사용자 결정). 파싱 실패 목록에서 빼고
-- 원본에 없음으로 센다. 정규화 판 26의 다시 정규화가 채운다.
ALTER TABLE body_block ADD COLUMN header_absent INTEGER NOT NULL DEFAULT 0;
""",
    )
)

INGESTION_MIGRATIONS.append(
    Migration(
        "ingestion",
        11,
        """
CREATE TABLE signature_image (
    mail_id INTEGER NOT NULL REFERENCES mail_body(mail_id) ON DELETE CASCADE,
    blob_hash TEXT NOT NULL,
    PRIMARY KEY (mail_id, blob_hash)
);
CREATE VIEW content_body_image AS
    SELECT b.* FROM body_image b WHERE NOT EXISTS (
        SELECT 1 FROM signature_image s WHERE s.mail_id=b.mail_id AND s.blob_hash=b.blob_hash
    );
CREATE VIEW content_attachment AS
    SELECT a.* FROM attachment a WHERE (a.content_id IS NULL AND a.is_inline=0) OR NOT EXISTS (
        SELECT 1 FROM signature_image s WHERE s.mail_id=a.mail_id AND s.blob_hash=a.blob_hash
    );
""",
        backfill_signature_images,
    )
)

INGESTION_MIGRATIONS.append(
    Migration(
        "ingestion",
        12,
        """
-- 인물 카드 이력 표에서 서명을 처음 쓴 때를 보이려고 first_at을 더한다(설계: person-card-design.md 2절).
ALTER TABLE contact_signature ADD COLUMN first_at TEXT;
""",
        backfill_signature_first_at,
    )
)
