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

INTERPRETATION_MIGRATIONS.append(
    Migration(
        "interpretation",
        4,
        """
CREATE TABLE thread_card (
 thread_id INTEGER PRIMARY KEY REFERENCES thread(id) ON DELETE CASCADE,
 status TEXT NOT NULL CHECK(status IN ('done','failed')),
 method TEXT NOT NULL CHECK(method IN ('llm','rule')),
 summary TEXT NOT NULL DEFAULT '' CHECK(length(summary)<=200),
 state TEXT NOT NULL DEFAULT 'unknown' CHECK(state IN ('open','resolved','unknown')),
 state_mail_id INTEGER, state_quote TEXT NOT NULL DEFAULT '',
 input_hash TEXT NOT NULL, failed_hash TEXT,
 format INTEGER NOT NULL DEFAULT 1, mail_count INTEGER NOT NULL DEFAULT 0,
 truncated INTEGER NOT NULL DEFAULT 0 CHECK(truncated IN (0,1)),
 dropped INTEGER NOT NULL DEFAULT 0, model TEXT,
 ai_run_id INTEGER REFERENCES ai_run(id), created_at TEXT NOT NULL
);
CREATE TABLE thread_card_mail (
 thread_id INTEGER NOT NULL REFERENCES thread_card(thread_id) ON DELETE CASCADE,
 mail_id INTEGER NOT NULL, line TEXT NOT NULL CHECK(length(line)<=100),
 role TEXT NOT NULL, body_hash TEXT NOT NULL,
 PRIMARY KEY(thread_id,mail_id)
);
CREATE INDEX thread_card_mail_mail ON thread_card_mail(mail_id);
CREATE TABLE thread_card_item (
 thread_id INTEGER NOT NULL REFERENCES thread_card(thread_id) ON DELETE CASCADE,
 seq INTEGER NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('decision','change','result','action')),
 text TEXT NOT NULL CHECK(length(text)<=120), owner TEXT NOT NULL DEFAULT '',
 due TEXT NOT NULL DEFAULT '', mail_id INTEGER NOT NULL, quote TEXT NOT NULL,
 item_state TEXT NOT NULL DEFAULT '', state_mail_id INTEGER,
 state_quote TEXT NOT NULL DEFAULT '', PRIMARY KEY(thread_id,seq)
);
-- 메일 행이 이미 지워져도 카드의 구성원 기록으로 찾아 같은 트랜잭션에서 지운다.
CREATE TRIGGER interpretation_purge_thread_card AFTER INSERT ON event
WHEN NEW.type='mail.purged'
BEGIN
 DELETE FROM thread_card WHERE thread_id IN (
  SELECT thread_id FROM thread_card_mail WHERE mail_id=json_extract(NEW.payload,'$.mail_id')
 );
END;
""",
    )
)

INTERPRETATION_MIGRATIONS.append(
    Migration(
        namespace="interpretation",
        version=5,
        sql="""
ALTER TABLE file_relation ADD COLUMN method TEXT NOT NULL DEFAULT 'llm' CHECK (method IN ('llm', 'rule'));
""",
    )
)

INTERPRETATION_MIGRATIONS.append(
    Migration(
        namespace="interpretation",
        version=6,
        sql="""
ALTER TABLE thread_card ADD COLUMN detail TEXT NOT NULL DEFAULT '' CHECK(length(detail)<=600);
ALTER TABLE thread_card ADD COLUMN detail_hash TEXT NOT NULL DEFAULT '';
""",
    )
)

INTERPRETATION_MIGRATIONS.append(
    Migration(
        namespace="interpretation",
        version=7,
        sql="""
-- 서명 칸(2026-11-28, 설계: design-docs/address-book-design.md 2절). 서명 글 해시마다 한 줄.
CREATE TABLE signature_fields (
 sig_hash TEXT PRIMARY KEY,
 org TEXT NOT NULL DEFAULT '',
 dept TEXT NOT NULL DEFAULT '',
 title TEXT NOT NULL DEFAULT '',
 method TEXT NOT NULL CHECK (method IN ('llm', 'rule')),
 status TEXT NOT NULL CHECK (status IN ('done', 'failed')),
 model TEXT,
 ai_run_id INTEGER,
 prompt_version TEXT,
 updated_at TEXT NOT NULL
);
""",
    )
)

INTERPRETATION_MIGRATIONS.append(
    Migration(
        namespace="interpretation",
        version=8,
        sql="""
-- 이슈 단위 스레드 카드 표(2026-12-06, 설계: design-docs/thread-card-issues-design.md).
CREATE TABLE thread_card_issue (
 thread_id INTEGER NOT NULL REFERENCES thread_card(thread_id) ON DELETE CASCADE,
 no INTEGER NOT NULL, title TEXT NOT NULL CHECK(length(title)<=80),
 status TEXT NOT NULL CHECK(status IN ('open','resolved','deferred','cancelled')),
 judgment TEXT NOT NULL CHECK(length(judgment)<=300), mail_id INTEGER NOT NULL, quote TEXT NOT NULL,
 opened_mail_id INTEGER NOT NULL, updated_at TEXT NOT NULL, PRIMARY KEY(thread_id,no)
);
CREATE TABLE thread_card_issue_history (
 thread_id INTEGER NOT NULL, issue_no INTEGER NOT NULL, seq INTEGER NOT NULL,
 status TEXT NOT NULL, reason TEXT NOT NULL CHECK(length(reason)<=300),
 mail_id INTEGER NOT NULL, quote TEXT NOT NULL, at TEXT NOT NULL,
 PRIMARY KEY(thread_id,issue_no,seq),
 FOREIGN KEY(thread_id,issue_no) REFERENCES thread_card_issue(thread_id,no) ON DELETE CASCADE
);
CREATE TABLE thread_card_issue_item (
 thread_id INTEGER NOT NULL, issue_no INTEGER NOT NULL, item_no INTEGER NOT NULL,
 kind TEXT NOT NULL CHECK(kind IN ('decision','action','open_point','fact')),
 text TEXT NOT NULL CHECK(length(text)<=200), mail_id INTEGER NOT NULL, quote TEXT NOT NULL,
 owner TEXT NOT NULL DEFAULT '', due TEXT NOT NULL DEFAULT '',
 direction TEXT NOT NULL DEFAULT '' CHECK(direction IN ('','mine','waiting','others')),
 item_state TEXT NOT NULL DEFAULT '', state_mail_id INTEGER, state_quote TEXT NOT NULL DEFAULT '',
 replaces_issue_no INTEGER, replaces_item_no INTEGER,
 PRIMARY KEY(thread_id,issue_no,item_no),
 FOREIGN KEY(thread_id,issue_no) REFERENCES thread_card_issue(thread_id,no) ON DELETE CASCADE
);
CREATE TABLE thread_card_issue_link (
 thread_id INTEGER NOT NULL, a INTEGER NOT NULL, b INTEGER NOT NULL, CHECK(a<b),
 PRIMARY KEY(thread_id,a,b),
 FOREIGN KEY(thread_id,a) REFERENCES thread_card_issue(thread_id,no) ON DELETE CASCADE,
 FOREIGN KEY(thread_id,b) REFERENCES thread_card_issue(thread_id,no) ON DELETE CASCADE
);
ALTER TABLE thread_card_mail ADD COLUMN file_hash TEXT NOT NULL DEFAULT '';
""",
    )
)

INTERPRETATION_MIGRATIONS.append(
    Migration(
        namespace="interpretation",
        version=9,
        sql="""
-- 회신 대상 메일 번호와 완전 삭제 시 회신 요약·관계 연쇄 삭제(2026-12-07).
ALTER TABLE mail_interpretation ADD COLUMN context_mail_id INTEGER;
CREATE INDEX mail_interpretation_context ON mail_interpretation(context_mail_id);
CREATE TRIGGER interpretation_purge_reply_summary AFTER INSERT ON event
WHEN NEW.type='mail.purged'
BEGIN
 DELETE FROM file_relation WHERE mail_id IN (
  SELECT mail_id FROM mail_interpretation
  WHERE context_mail_id = json_extract(NEW.payload,'$.mail_id')
 );
 DELETE FROM mail_interpretation
 WHERE context_mail_id = json_extract(NEW.payload,'$.mail_id');
END;
""",
    )
)

INTERPRETATION_MIGRATIONS.append(
    Migration(
        namespace="interpretation",
        version=10,
        sql="""
-- 메일 요약 저장 상한 100자 -> 150자(2026-12-07 사용자 결정). 기존 행·외래 키·색인·완전 삭제 트리거 보존.
CREATE TABLE mail_interpretation_new (
 mail_id INTEGER PRIMARY KEY REFERENCES mail(id) ON DELETE CASCADE,
 status TEXT NOT NULL CHECK (status IN ('done', 'failed')),
 summary TEXT NOT NULL CHECK (length(summary) <= 150),
 summary_method TEXT NOT NULL CHECK (summary_method IN ('llm', 'body', 'record_only')),
 input_hash TEXT NOT NULL,
 model TEXT,
 ai_run_id INTEGER REFERENCES ai_run(id),
 context_mail_id INTEGER
);
INSERT INTO mail_interpretation_new (
 mail_id, status, summary, summary_method, input_hash, model, ai_run_id, context_mail_id
)
SELECT mail_id, status, summary, summary_method, input_hash, model, ai_run_id, context_mail_id
FROM mail_interpretation;
DROP TRIGGER IF EXISTS interpretation_purge_reply_summary;
DROP TABLE mail_interpretation;
ALTER TABLE mail_interpretation_new RENAME TO mail_interpretation;
CREATE INDEX mail_interpretation_context ON mail_interpretation(context_mail_id);
CREATE TRIGGER interpretation_purge_reply_summary AFTER INSERT ON event
WHEN NEW.type='mail.purged'
BEGIN
 DELETE FROM file_relation WHERE mail_id IN (
  SELECT mail_id FROM mail_interpretation
  WHERE context_mail_id = json_extract(NEW.payload,'$.mail_id')
 );
 DELETE FROM mail_interpretation
 WHERE context_mail_id = json_extract(NEW.payload,'$.mail_id');
END;
""",
    )
)

INTERPRETATION_MIGRATIONS.append(
    Migration(
        namespace="interpretation",
        version=11,
        sql="""
-- 상세 인물 카드(설계: design-docs/person-card-design.md 3절).
CREATE TABLE person_card (
 address TEXT PRIMARY KEY,
 status TEXT NOT NULL CHECK (status IN ('done', 'failed')),
 summary_md TEXT NOT NULL DEFAULT '',
 covered_mail_id INTEGER NOT NULL DEFAULT 0,
 input_hash TEXT NOT NULL DEFAULT '',
 model TEXT,
 ai_run_id INTEGER REFERENCES ai_run(id),
 format INTEGER NOT NULL DEFAULT 1,
 hidden INTEGER NOT NULL DEFAULT 0 CHECK (hidden IN (0, 1)),
 created_at TEXT NOT NULL,
 updated_at TEXT NOT NULL
);
CREATE TABLE person_card_role (
 address TEXT NOT NULL REFERENCES person_card(address) ON DELETE CASCADE,
 thread_id INTEGER NOT NULL REFERENCES thread(id) ON DELETE CASCADE,
 role TEXT NOT NULL DEFAULT '',
 updated_mail_id INTEGER NOT NULL DEFAULT 0,
 PRIMARY KEY (address, thread_id)
);
CREATE INDEX person_card_role_thread ON person_card_role(thread_id);
""",
    )
)
