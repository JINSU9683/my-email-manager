"""첨부 이름 색인 읽기. 검색 후보와 질문 도구(find_attachment)가 함께 쓴다."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Collection, Sequence

import sqlite_vec  # type: ignore[import-untyped]

from mailmgr.core.embedding import Embedding, EmbeddingNotReady
from mailmgr.core.embedding.readiness import query_readiness_budget
from mailmgr.features.search.adapters.kiwi import Tokenizer, default_tokenizer
from mailmgr.features.search.domain.filenames import name_chunks

NAME_CANDIDATES = 20


def filename_expression(tokenizer: Tokenizer, query: str) -> str:
    """메일 키워드와 같은 Kiwi 규칙의 단어(`words`)와 복합명사 조각(`grams`)을 OR로 찾는다."""
    words = dict.fromkeys([*tokenizer(query).split(), *name_chunks(query)])
    literals = ['words : "' + word.replace('"', '""') + '"' for word in words]
    return " OR ".join([*literals, *tokenizer.gram_phrases(query, ("grams",))])


def filename_index_ready(conn: sqlite3.Connection) -> bool:
    try:
        return conn.execute("SELECT 1 FROM filename_index LIMIT 1").fetchone() is not None
    except sqlite3.OperationalError:
        # 이름 색인 표가 아직 없는 저장소는 이름 색인 없이 동작한다.
        return False


def keyword_filenames(
    conn: sqlite3.Connection,
    query: str,
    *,
    tokenizer: Tokenizer | None = None,
    limit: int = NAME_CANDIDATES,
    name_keys: Collection[str] | None = None,
) -> list[str]:
    """키워드가 맞은 이름 키를 bm25 순서로 돌려준다."""
    if limit <= 0 or not filename_index_ready(conn):
        return []
    expression = filename_expression(tokenizer or default_tokenizer(), query)
    if not expression:
        return []
    scope = "" if name_keys is None else " AND f.name_key IN (SELECT value FROM json_each(?))"
    params = (expression, limit) if name_keys is None else (expression, json.dumps(list(name_keys)), limit)
    return [
        str(row[0])
        for row in conn.execute(
            "SELECT f.name_key FROM filename_fts JOIN filename_index f ON f.id=filename_fts.rowid"  # noqa: S608
            " WHERE filename_fts MATCH ?" + scope + " ORDER BY bm25(filename_fts),f.id LIMIT ?",
            params,
        )
    ]


def nearest_filenames(
    conn: sqlite3.Connection,
    vector: Sequence[float],
    *,
    limit: int = NAME_CANDIDATES,
    name_keys: Collection[str] | None = None,
) -> list[tuple[str, float]]:
    """(이름 키, 코사인 거리)를 가까운 순서로 돌려준다."""
    if limit <= 0 or not filename_index_ready(conn):
        return []
    params: tuple[object, ...] = (sqlite_vec.serialize_float32(list(vector)), limit)
    scope = ""
    if name_keys is not None:
        scope = (
            " AND v.filename_id IN (SELECT id FROM filename_index"
            " WHERE name_key IN (SELECT value FROM json_each(?)))"
        )
        params = (*params, json.dumps(list(name_keys)))
    return [
        (str(row[0]), float(row[1]))
        for row in conn.execute(
            "SELECT f.name_key,v.distance FROM filename_vec v JOIN filename_index f ON f.id=v.filename_id"  # noqa: S608
            " WHERE v.embedding MATCH ? AND k=?" + scope + " ORDER BY v.distance,f.id",
            params,
        )
    ]


class FilenameMatcher:
    """질문 도구용 이름 찾기. ② 키워드, ③ 이름 벡터(의미 검색 준비 때만)."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        embedding: Embedding | None,
        *,
        tokenizer: Tokenizer | None = None,
        ready_wait: float = 15.0,
    ) -> None:
        self.conn, self.embedding, self.tokenizer, self.ready_wait = conn, embedding, tokenizer, ready_wait

    def keyword(self, name: str, *, limit: int = NAME_CANDIDATES) -> list[str]:
        return keyword_filenames(self.conn, name, tokenizer=self.tokenizer, limit=limit)

    def similar(self, name: str, *, limit: int = 5) -> list[str]:
        if self.embedding is None or not filename_index_ready(self.conn):
            return []
        try:
            with query_readiness_budget(self.ready_wait):
                vector = self.embedding.encode_query(name)
        except EmbeddingNotReady:
            return []
        return [key for key, _ in nearest_filenames(self.conn, vector, limit=limit)]
