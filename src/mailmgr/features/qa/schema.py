"""qa 소유 사용자 입력 표. 색인·AI층 재구성과 독립적으로 보관한다."""

from mailmgr.core.store import Migration

CHAT_DB_FILE = "chat.db"

CHAT_MIGRATIONS = [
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
                           'timeout','source_gone','interrupted','internal','context_full')),
 started_at TEXT NOT NULL, finished_at TEXT,
 main_calls INTEGER NOT NULL DEFAULT 0, llm_calls INTEGER NOT NULL DEFAULT 0,
 research_count INTEGER NOT NULL DEFAULT 0,
 input_tokens INTEGER NOT NULL DEFAULT 0, cached_input_tokens INTEGER NOT NULL DEFAULT 0,
 output_tokens INTEGER NOT NULL DEFAULT 0, context_tokens INTEGER, context_limit INTEGER,
 UNIQUE(conversation_id,seq)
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
CREATE TABLE event_cursor (
 subscriber TEXT PRIMARY KEY, last_event_id INTEGER NOT NULL
);
""",
    ),
]

QA_EVAL_MIGRATIONS = [
    Migration(
        "qa",
        1,
        """
CREATE TABLE qa_eval_run (
 id INTEGER PRIMARY KEY AUTOINCREMENT, started_at TEXT NOT NULL, finished_at TEXT,
 settings TEXT NOT NULL DEFAULT '{}', questions INTEGER NOT NULL,
 citation_accuracy REAL, unknown_rate REAL, answer_accuracy REAL, unknown_accuracy REAL,
 avg_seconds REAL, avg_calls REAL, by_type TEXT NOT NULL DEFAULT '{}', details TEXT NOT NULL DEFAULT '[]',
 judged_accuracy REAL, judge_failed INTEGER NOT NULL DEFAULT 0
);
""",
    ),
]
