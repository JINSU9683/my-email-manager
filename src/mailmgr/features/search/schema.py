"""검색 모듈만 쓰는 재생성 가능한 색인 표."""

from mailmgr.core.store import Migration

SEARCH_MIGRATIONS = [
    Migration(
        "search",
        1,
        """
CREATE TABLE index_source (
 owner_kind TEXT NOT NULL, owner_key TEXT NOT NULL,
 input_hash TEXT NOT NULL, triage_state TEXT NOT NULL,
 embed_model TEXT NOT NULL, indexed_at TEXT NOT NULL,
 PRIMARY KEY (owner_kind, owner_key)
);
CREATE TABLE index_chunk (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 owner_kind TEXT NOT NULL, owner_key TEXT NOT NULL, seq INTEGER NOT NULL,
 text TEXT NOT NULL, token_count INTEGER NOT NULL, embed_model TEXT NOT NULL,
 UNIQUE (owner_kind, owner_key, seq),
 FOREIGN KEY (owner_kind, owner_key) REFERENCES index_source(owner_kind, owner_key) ON DELETE CASCADE
);
CREATE VIRTUAL TABLE chunk_vec USING vec0(
 chunk_id INTEGER PRIMARY KEY,
 embedding float[1024] distance_metric=cosine,
 owner_kind TEXT, triage_state TEXT
);
CREATE VIRTUAL TABLE mail_fts USING fts5(subject, body, attachments, tokenize='unicode61');
""",
    ),
    Migration(
        "search",
        2,
        """
DROP TABLE chunk_vec;
DROP TABLE index_chunk;
DROP TABLE index_source;
DROP TABLE mail_fts;
CREATE TABLE index_source (
 owner_kind TEXT NOT NULL, owner_key TEXT NOT NULL,
 input_hash TEXT NOT NULL, triage_state TEXT NOT NULL,
 embed_model TEXT NOT NULL, indexed_at TEXT NOT NULL,
 PRIMARY KEY (owner_kind, owner_key)
);
CREATE TABLE index_chunk (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 owner_kind TEXT NOT NULL, owner_key TEXT NOT NULL, seq INTEGER NOT NULL,
 part TEXT NOT NULL CHECK (part IN ('mail_body','attachment_text','scan_text','image_text')),
 start INTEGER NOT NULL CHECK (start >= 0), end INTEGER NOT NULL CHECK (end > start),
 token_count INTEGER NOT NULL, embed_model TEXT NOT NULL,
 UNIQUE (owner_kind, owner_key, seq),
 FOREIGN KEY (owner_kind, owner_key) REFERENCES index_source(owner_kind, owner_key) ON DELETE CASCADE
);
CREATE VIRTUAL TABLE chunk_vec USING vec0(
 chunk_id INTEGER PRIMARY KEY,
 embedding float[1024] distance_metric=cosine,
 owner_kind TEXT, triage_state TEXT
);
CREATE VIRTUAL TABLE mail_fts USING fts5(subject, body, attachments, content='', tokenize='unicode61');
CREATE TABLE fts_doc (
 docid INTEGER PRIMARY KEY, mail_id INTEGER NOT NULL, live INTEGER NOT NULL CHECK (live IN (0,1))
);
CREATE UNIQUE INDEX fts_doc_live_mail ON fts_doc(mail_id) WHERE live=1;
""",
    ),
    Migration(
        "search",
        3,
        """
DROP TABLE mail_fts;
CREATE VIRTUAL TABLE mail_fts USING fts5(
 subject, body, attachments, grams, content='', tokenize='unicode61'
);
DELETE FROM fts_doc;
CREATE TABLE search_keyword_rebuild (id INTEGER PRIMARY KEY CHECK (id=1));
INSERT INTO search_keyword_rebuild VALUES (1);
""",
    ),
    Migration(
        "search",
        4,
        "ALTER TABLE index_source ADD COLUMN raw_input_hash TEXT NOT NULL DEFAULT '';",
    ),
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
        6,
        # 첨부를 빼고 찾을 수 있게 조각 칸을 제목·본문(grams)과 첨부(file_grams)로 나눈다.
        # 벡터는 그대로 두고 다음 색인 실행 끝에 키워드 색인만 원천에서 다시 채운다.
        """
DROP TABLE mail_fts;
CREATE VIRTUAL TABLE mail_fts USING fts5(
 subject, body, attachments, grams, file_grams, content='', tokenize='unicode61'
);
DELETE FROM fts_doc;
INSERT OR IGNORE INTO search_keyword_rebuild VALUES (1);
""",
    ),
    Migration(
        "search",
        7,
        # 첨부 이름만 따로 색인한다. 본문·첨부 조각의 chunk_vec와 나눠 이름 벡터가
        # 조각 상위 자리를 빼앗지 않게 하고, 이름 찾기가 조각 표를 훑지 않게 한다.
        # 비어 있게 만들고 다음 색인 실행 끝에서 대상 이름 집합과 맞춘다.
        """
CREATE TABLE filename_index (
 id INTEGER PRIMARY KEY,
 name_key TEXT UNIQUE NOT NULL, name TEXT NOT NULL,
 input_hash TEXT NOT NULL, embed_model TEXT NOT NULL, indexed_at TEXT NOT NULL
);
CREATE VIRTUAL TABLE filename_fts USING fts5(words, grams, content='', tokenize='unicode61');
CREATE VIRTUAL TABLE filename_vec USING vec0(
 filename_id INTEGER PRIMARY KEY,
 embedding float[1024] distance_metric=cosine
);
""",
    ),
    Migration(
        "search",
        8,
        "ALTER TABLE search_eval_run ADD COLUMN extra TEXT NOT NULL DEFAULT '{}';",
    ),
    Migration(
        "search",
        9,
        """
CREATE TABLE thread_index (
 thread_id INTEGER PRIMARY KEY,
 input_hash TEXT NOT NULL, embed_model TEXT NOT NULL, indexed_at TEXT NOT NULL
);
CREATE VIRTUAL TABLE thread_vec USING vec0(
 thread_id INTEGER PRIMARY KEY,
 embedding float[1024] distance_metric=cosine
);
""",
    ),
    Migration(
        "search",
        10,
        # 청크 번호와 벡터를 보존하면서 원천 칸에 인용을 허용한다.
        """
ALTER TABLE index_chunk RENAME TO index_chunk_v9;
CREATE TABLE index_chunk (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 owner_kind TEXT NOT NULL, owner_key TEXT NOT NULL, seq INTEGER NOT NULL,
 part TEXT NOT NULL CHECK (part IN ('mail_body','quote','attachment_text','scan_text','image_text')),
 start INTEGER NOT NULL CHECK (start >= 0), end INTEGER NOT NULL CHECK (end > start),
 token_count INTEGER NOT NULL, embed_model TEXT NOT NULL,
 UNIQUE (owner_kind, owner_key, seq),
 FOREIGN KEY (owner_kind, owner_key) REFERENCES index_source(owner_kind, owner_key) ON DELETE CASCADE
);
INSERT INTO index_chunk(id,owner_kind,owner_key,seq,part,start,end,token_count,embed_model)
 SELECT id,owner_kind,owner_key,seq,part,start,end,token_count,embed_model FROM index_chunk_v9;
UPDATE sqlite_sequence
 SET seq=MAX(seq, COALESCE((SELECT seq FROM sqlite_sequence WHERE name='index_chunk_v9'),0))
 WHERE name='index_chunk';
DROP TABLE index_chunk_v9;
CREATE INDEX search_quote_owner ON index_chunk(owner_key) WHERE owner_kind='mail' AND part='quote';
CREATE INDEX search_body_block_quoted ON body_block(quoted_mail_id) WHERE kind='quote';
""",
    ),
    Migration(
        "search",
        11,
        # 주소록 색인(2026-11-28, 설계: design-docs/address-book-design.md 4절). 다음 색인 실행 끝에서 채운다.
        """
CREATE TABLE person_index (
 id INTEGER PRIMARY KEY,
 address TEXT UNIQUE NOT NULL,
 input_hash TEXT NOT NULL, embed_model TEXT NOT NULL, indexed_at TEXT NOT NULL
);
CREATE VIRTUAL TABLE person_fts USING fts5(words, grams, content='', tokenize='unicode61');
CREATE VIRTUAL TABLE person_vec USING vec0(
 person_id INTEGER PRIMARY KEY,
 embedding float[1024] distance_metric=cosine
);
""",
    ),
    Migration(
        "search",
        12,
        # 다음 증분 색인에서 기존 인용 소유자와 새로 색인할 복원 메일만 다시 살핀다.
        """
DELETE FROM job_mail_done WHERE stage='search.index' AND mail_id IN (
    SELECT id FROM mail WHERE is_restored=1
    UNION SELECT CAST(owner_key AS INTEGER) FROM index_chunk WHERE owner_kind='mail' AND part='quote'
);
""",
    ),
]
