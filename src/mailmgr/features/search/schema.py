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
    )
]
