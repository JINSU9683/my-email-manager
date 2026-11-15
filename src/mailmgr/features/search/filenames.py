"""첨부 이름 색인 읽기. 검색 후보와 질문 도구(find_attachment)가 함께 쓴다."""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence

import sqlite_vec  # type: ignore[import-untyped]

from mailmgr.core.embedding import Embedding, EmbeddingNotReady
from mailmgr.core.embedding.readiness import query_readiness_budget
from mailmgr.features.search.adapters.kiwi import Tokenizer, default_tokenizer
from mailmgr.features.search.domain.filenames import filename_key, name_chunks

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
    conn: sqlite3.Connection, query: str, *, tokenizer: Tokenizer | None = None, limit: int = NAME_CANDIDATES
) -> list[str]:
    """키워드가 맞은 이름 키를 bm25 순서로 돌려준다."""
    if limit <= 0 or not filename_index_ready(conn):
        return []
    expression = filename_expression(tokenizer or default_tokenizer(), query)
    if not expression:
        return []
    return [
        str(row[0])
        for row in conn.execute(
            "SELECT f.name_key FROM filename_fts JOIN filename_index f ON f.id=filename_fts.rowid"
            " WHERE filename_fts MATCH ? ORDER BY bm25(filename_fts),f.id LIMIT ?",
            (expression, limit),
        )
    ]


def nearest_filenames(
    conn: sqlite3.Connection, vector: Sequence[float], *, limit: int = NAME_CANDIDATES
) -> list[tuple[str, float]]:
    """(이름 키, 코사인 거리)를 가까운 순서로 돌려준다."""
    if limit <= 0 or not filename_index_ready(conn):
        return []
    return [
        (str(row[0]), float(row[1]))
        for row in conn.execute(
            "SELECT f.name_key,v.distance FROM filename_vec v JOIN filename_index f ON f.id=v.filename_id"
            " WHERE v.embedding MATCH ? AND k=? ORDER BY v.distance,f.id",
            (sqlite_vec.serialize_float32(list(vector)), limit),
        )
    ]


def attachments_by_name(
    conn: sqlite3.Connection, keys: Sequence[str] | None = None
) -> dict[str, list[tuple[int, str]]]:
    """이름 키 → 그 이름의 본문 밖 첨부 [(메일 번호, 파일 이름)]. keys가 없으면 모든 이름.

    대상 메일 판정은 호출자가 한다.
    """
    wanted = set(keys) if keys is not None else None
    result: dict[str, list[tuple[int, str]]] = {}
    if wanted is not None and not wanted:
        return result
    for mid, filename in conn.execute(
        "SELECT mail_id,filename FROM attachment WHERE is_inline=0 AND filename IS NOT NULL"
        " ORDER BY mail_id,ordinal"
    ):
        key = filename_key(str(filename))
        if key and (wanted is None or key in wanted):
            result.setdefault(key, []).append((int(mid), str(filename)))
    return result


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
