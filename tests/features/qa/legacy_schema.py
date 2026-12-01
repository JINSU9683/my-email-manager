"""qa 소유 사용자 입력 표. 색인·AI층 재구성과 독립적으로 보관한다."""

from mailmgr.core.store import Migration

QA_MIGRATIONS = [
    Migration(
        "qa",
        1,
        """
CREATE TABLE qa_conversation (
 id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL,
 created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
 summary TEXT NOT NULL DEFAULT '', summary_upto_seq INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE qa_turn (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 conversation_id INTEGER NOT NULL REFERENCES qa_conversation(id) ON DELETE CASCADE,
 seq INTEGER NOT NULL, question TEXT NOT NULL,
 status TEXT NOT NULL CHECK(status IN ('running','done','failed','stopped')),
 outcome TEXT CHECK(outcome IN ('answered','partial','unknown')), answer_md TEXT,
 not_found TEXT NOT NULL DEFAULT '[]', removed_count INTEGER NOT NULL DEFAULT 0,
 notices TEXT NOT NULL DEFAULT '[]', process TEXT NOT NULL DEFAULT '{}',
 error TEXT CHECK(error IN ('llm_unavailable','rate_limited','tools_unsupported','verify_failed',
                           'timeout','source_gone','interrupted','internal')),
 started_at TEXT NOT NULL, finished_at TEXT,
 main_calls INTEGER NOT NULL DEFAULT 0, llm_calls INTEGER NOT NULL DEFAULT 0,
 research_count INTEGER NOT NULL DEFAULT 0, UNIQUE(conversation_id,seq)
);
CREATE TABLE qa_citation (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 turn_id INTEGER NOT NULL REFERENCES qa_turn(id) ON DELETE CASCADE,
 number INTEGER NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('mail','query')),
 mail_id INTEGER, query TEXT, UNIQUE(turn_id,number)
);
CREATE TABLE qa_citation_excerpt (
 citation_id INTEGER NOT NULL REFERENCES qa_citation(id) ON DELETE CASCADE,
 seq INTEGER NOT NULL, text TEXT NOT NULL, fallback TEXT NOT NULL, owner_kind TEXT NOT NULL,
 part TEXT NOT NULL, attachment_id INTEGER, blob_hash TEXT, PRIMARY KEY(citation_id,seq)
);
CREATE TABLE qa_citation_mail (
 citation_id INTEGER NOT NULL REFERENCES qa_citation(id) ON DELETE CASCADE,
 seq INTEGER NOT NULL, mail_id INTEGER NOT NULL, PRIMARY KEY(citation_id,seq)
);
CREATE TABLE qa_turn_mail (
 turn_id INTEGER NOT NULL REFERENCES qa_turn(id) ON DELETE CASCADE,
 mail_id INTEGER NOT NULL, PRIMARY KEY(turn_id,mail_id)
);
CREATE INDEX qa_turn_mail_mail ON qa_turn_mail(mail_id);
CREATE TABLE qa_eval_run (
 id INTEGER PRIMARY KEY AUTOINCREMENT, started_at TEXT NOT NULL, finished_at TEXT,
 settings TEXT NOT NULL DEFAULT '{}', questions INTEGER NOT NULL,
 citation_accuracy REAL, unknown_rate REAL, answer_accuracy REAL, unknown_accuracy REAL,
 avg_seconds REAL, avg_calls REAL, by_type TEXT NOT NULL DEFAULT '{}', details TEXT NOT NULL DEFAULT '[]'
);
CREATE TRIGGER qa_replace_restored AFTER INSERT ON event
WHEN NEW.type='mail.purged' AND json_extract(NEW.payload,'$.reason')='restored_replaced'
 AND json_extract(NEW.payload,'$.by') IS NOT NULL
BEGIN
 UPDATE qa_citation SET mail_id=json_extract(NEW.payload,'$.by')
  WHERE mail_id=json_extract(NEW.payload,'$.mail_id');
 UPDATE qa_citation_mail SET mail_id=json_extract(NEW.payload,'$.by')
  WHERE mail_id=json_extract(NEW.payload,'$.mail_id');
 INSERT OR IGNORE INTO qa_turn_mail(turn_id,mail_id)
  SELECT turn_id,json_extract(NEW.payload,'$.by') FROM qa_turn_mail
  WHERE mail_id=json_extract(NEW.payload,'$.mail_id');
 DELETE FROM qa_turn_mail WHERE mail_id=json_extract(NEW.payload,'$.mail_id')
  AND mail_id!=json_extract(NEW.payload,'$.by');
END;
CREATE TRIGGER qa_purge_conversation AFTER INSERT ON event
WHEN NEW.type='mail.purged' AND (
 COALESCE(json_extract(NEW.payload,'$.reason'),'')!='restored_replaced'
 OR json_extract(NEW.payload,'$.by') IS NULL)
BEGIN
 DELETE FROM qa_conversation WHERE id IN (
  SELECT t.conversation_id FROM qa_turn t JOIN qa_turn_mail m ON m.turn_id=t.id
  WHERE m.mail_id=json_extract(NEW.payload,'$.mail_id')
 );
END;
""",
    ),
    # 판정 정확: 로컬 모델 판정 비율과 판정 호출 실패 건수(숫자만).
    Migration(
        "qa",
        2,
        """
ALTER TABLE qa_eval_run ADD COLUMN judged_accuracy REAL;
ALTER TABLE qa_eval_run ADD COLUMN judge_failed INTEGER NOT NULL DEFAULT 0;
""",
    ),
    # 턴이 쓴 모델 토큰 누적(입력, 그중 캐시 입력, 출력). 외부 API 비용을 보기 위한 숫자만 둔다.
    Migration(
        "qa",
        3,
        """
ALTER TABLE qa_turn ADD COLUMN input_tokens INTEGER NOT NULL DEFAULT 0;
ALTER TABLE qa_turn ADD COLUMN cached_input_tokens INTEGER NOT NULL DEFAULT 0;
ALTER TABLE qa_turn ADD COLUMN output_tokens INTEGER NOT NULL DEFAULT 0;
""",
    ),
]

LEGACY_SEARCH_EVAL_MIGRATIONS = [
    Migration(
        "search",
        5,
        """
CREATE TABLE search_eval_question (
 id TEXT PRIMARY KEY, question TEXT NOT NULL, answer_mail_ids TEXT NOT NULL,
 type TEXT NOT NULL, source TEXT NOT NULL CHECK (source IN ('sample','user')),
 enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0,1))
);
CREATE TABLE search_eval_run (
 id INTEGER PRIMARY KEY, started_at TEXT NOT NULL, settings TEXT NOT NULL,
 recall_at_10 REAL NOT NULL, mrr REAL NOT NULL, by_type TEXT NOT NULL, timings TEXT NOT NULL
);
""",
    ),
    Migration(
        "search",
        8,
        "ALTER TABLE search_eval_run ADD COLUMN extra TEXT NOT NULL DEFAULT '{}';",
    ),
]
