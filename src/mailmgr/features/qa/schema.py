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
    Migration(
        "qa",
        2,
        """
ALTER TABLE qa_conversation ADD COLUMN last_prompt_date TEXT;
ALTER TABLE qa_turn ADD COLUMN answer_units TEXT NOT NULL DEFAULT '[]';
CREATE TABLE qa_message (
 conversation_id INTEGER NOT NULL REFERENCES qa_conversation(id) ON DELETE CASCADE,
 turn_id INTEGER REFERENCES qa_turn(id) ON DELETE CASCADE,
 seq INTEGER NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('human','ai','tool')),
 content TEXT NOT NULL, mail_ids TEXT NOT NULL, chars INTEGER NOT NULL, created_at TEXT NOT NULL,
 endpoint_kind TEXT NOT NULL, tool_mode TEXT NOT NULL, prompt_date TEXT,
 PRIMARY KEY(conversation_id,seq)
);
CREATE INDEX qa_message_turn ON qa_message(turn_id);
CREATE TABLE qa_ledger (
 conversation_id INTEGER NOT NULL REFERENCES qa_conversation(id) ON DELETE CASCADE,
 turn_id INTEGER NOT NULL REFERENCES qa_turn(id) ON DELETE CASCADE,
 kind TEXT NOT NULL CHECK(kind IN ('evidence','images')), number INTEGER NOT NULL, entry TEXT NOT NULL,
 PRIMARY KEY(conversation_id,kind,number)
);
CREATE INDEX qa_ledger_turn ON qa_ledger(turn_id);
CREATE TABLE qa_skill_read (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 conversation_id INTEGER NOT NULL REFERENCES qa_conversation(id) ON DELETE CASCADE,
 turn_id INTEGER NOT NULL REFERENCES qa_turn(id) ON DELETE CASCADE,
 name TEXT NOT NULL, digest TEXT NOT NULL
);
CREATE INDEX qa_skill_read_conversation ON qa_skill_read(conversation_id,id);
""",
    ),
    Migration(
        "qa",
        3,
        """
CREATE TABLE qa_context (
 conversation_id INTEGER PRIMARY KEY REFERENCES qa_conversation(id) ON DELETE CASCADE,
 model TEXT NOT NULL, tokens INTEGER NOT NULL, input_limit INTEGER NOT NULL,
 sent_chars INTEGER NOT NULL, message_chars INTEGER NOT NULL, valid INTEGER NOT NULL, overhead_chars INTEGER
);
CREATE TABLE qa_compaction (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 conversation_id INTEGER NOT NULL REFERENCES qa_conversation(id) ON DELETE CASCADE,
 turn_id INTEGER REFERENCES qa_turn(id) ON DELETE SET NULL,
 trigger TEXT NOT NULL CHECK(trigger IN ('auto','overflow','manual')),
 instructions TEXT NOT NULL, summary TEXT NOT NULL,
 before INTEGER NOT NULL, after INTEGER NOT NULL, created_at TEXT NOT NULL
);
CREATE INDEX qa_compaction_conversation ON qa_compaction(conversation_id,id);
""",
    ),
    # 압축 방식(native: 메인 모델에 같은 앞부분, text: 글로 풀어 qa_compact)과 대비책으로 넘어간 이유.
    Migration(
        "qa",
        4,
        """
ALTER TABLE qa_compaction ADD COLUMN method TEXT NOT NULL DEFAULT 'text'
 CHECK(method IN ('native','text'));
ALTER TABLE qa_compaction ADD COLUMN reason TEXT
 CHECK(reason IS NULL OR reason IN ('too_large','tool_call','empty','overflow','error'));
""",
    ),
    # 출력 한도 끊김(length)을 대비책 이유로 따로 남기고, 메인 모델 요약을 분량 상한에서 자른 표시(truncated).
    # SQLite는 CHECK를 바꿀 수 없어 표를 다시 만든다.
    Migration(
        "qa",
        5,
        """
CREATE TABLE qa_compaction_new (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 conversation_id INTEGER NOT NULL REFERENCES qa_conversation(id) ON DELETE CASCADE,
 turn_id INTEGER REFERENCES qa_turn(id) ON DELETE SET NULL,
 trigger TEXT NOT NULL CHECK(trigger IN ('auto','overflow','manual')),
 instructions TEXT NOT NULL, summary TEXT NOT NULL,
 before INTEGER NOT NULL, after INTEGER NOT NULL, created_at TEXT NOT NULL,
 method TEXT NOT NULL DEFAULT 'text' CHECK(method IN ('native','text')),
 reason TEXT CHECK(reason IS NULL OR reason IN ('too_large','tool_call','empty','length','overflow','error')),
 truncated INTEGER NOT NULL DEFAULT 0 CHECK(truncated IN (0,1))
);
INSERT INTO qa_compaction_new
 (id,conversation_id,turn_id,trigger,instructions,summary,before,after,created_at,method,reason)
 SELECT id,conversation_id,turn_id,trigger,instructions,summary,before,after,created_at,method,reason
 FROM qa_compaction;
DROP TABLE qa_compaction;
ALTER TABLE qa_compaction_new RENAME TO qa_compaction;
CREATE INDEX qa_compaction_conversation ON qa_compaction(conversation_id,id);
""",
    ),
    Migration(
        "qa",
        6,
        """
CREATE TABLE qa_observed_mail (
 turn_id INTEGER PRIMARY KEY REFERENCES qa_turn(id) ON DELETE CASCADE,
 mail_ids TEXT NOT NULL
);
""",
    ),
    # 실패 원인(2026-12-13): 코드·단계·span·짧은 원인. 메일 글과 예외 메시지는 넣지 않는다.
    Migration("qa", 7, "ALTER TABLE qa_turn ADD COLUMN failure TEXT;"),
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
