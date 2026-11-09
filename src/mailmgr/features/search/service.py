"""소유마다 입력을 비교하고 벡터·키워드·진행 위치를 같은 묶음에 저장한다."""

from __future__ import annotations

import math
import sqlite3
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

import sqlite_vec  # type: ignore[import-untyped]

from mailmgr.core.embedding import DIMENSION, Embedding, ModelMismatch
from mailmgr.core.jobs import BatchContext, BatchResult, GpuLease
from mailmgr.core.markdown.text import plain_text
from mailmgr.core.store import now_utc
from mailmgr.features.search.adapters.kiwi import default_tokenizer
from mailmgr.features.search.adapters.tokens import model_counter
from mailmgr.features.search.domain.grams import gram_field
from mailmgr.features.search.domain.rules import (
    TokenCounter,
    clean_text,
    context_lines,
    index_spans,
    input_fingerprint,
    is_short_reply,
    source_text,
    vector_text,
    without_signature,
)

INDEX = "search.index"
ELIGIBLE = frozenset({"indexed", "record_only"})
MailState = Callable[[sqlite3.Connection, int], str | None]
PinModel = Callable[[sqlite3.Connection, str, int], None]


def clear_index(conn: sqlite3.Connection) -> None:
    """검색 소유 표만 비운다. 호출자의 트랜잭션에 참여한다."""
    conn.execute("INSERT INTO mail_fts(mail_fts) VALUES ('delete-all')")
    for table in ("chunk_vec", "index_chunk", "index_source", "fts_doc", "search_keyword_rebuild"):
        conn.execute(f"DELETE FROM {table}")  # noqa: S608 - 고정된 검색 표 목록


class StaleChunk(ValueError):
    """원천이 바뀌어 저장된 위치를 다시 색인해야 한다."""


@dataclass(frozen=True)
class Source:
    kind: str
    key: str
    state: str
    part: str
    content: str
    prefix: str
    suffix: str
    spans: list[tuple[int, int]]
    keywords: tuple[str, str, str] | None = None
    grams: str = ""

    @property
    def texts(self) -> list[str]:
        return [vector_text(self.prefix, self.content[start:end], self.suffix) for start, end in self.spans]

    @property
    def fingerprint(self) -> str:
        # 조각은 기존 키워드에서 파생한다. 규칙 판은 FTS 마이그레이션으로 관리해
        # 지문을 유지하고 키워드 칸 추가 때문에 벡터를 다시 만들지 않는다.
        return input_fingerprint(self.texts, self.keywords or ())


@dataclass(frozen=True)
class FileInput:
    kind: str
    key: str
    name: str
    description: str
    text: str
    keywords: str
    part: str
    keyword_tokens: list[tuple[str, str]]


FileCache = dict[tuple[str, str], FileInput]


def _files(conn: sqlite3.Connection, mid: int) -> list[tuple[str, str, str]]:
    """interpretation.mail_files와 같은 선택 규칙을 SQL로 구현한다."""
    result: list[tuple[str, str, str]] = []
    for row in conn.execute(
        "SELECT b.blob_hash, a.filename FROM body_image b"
        " LEFT JOIN image i ON i.blob_hash=b.blob_hash"
        " LEFT JOIN attachment a ON a.id=(SELECT aa.id FROM attachment aa"
        " WHERE aa.mail_id=b.mail_id AND aa.blob_hash=b.blob_hash ORDER BY aa.ordinal LIMIT 1)"
        " WHERE b.mail_id=? AND COALESCE(i.is_decorative,0)=0 ORDER BY b.seq",
        (mid,),
    ):
        result.append(("image", row["blob_hash"], row["filename"] or f"image{len(result) + 1}"))
    for row in conn.execute(
        "SELECT a.blob_hash, a.filename FROM attachment a"
        " LEFT JOIN image i ON i.blob_hash=a.blob_hash"
        " WHERE a.mail_id=? AND a.is_inline=0 AND a.blob_hash IS NOT NULL"
        " AND COALESCE(i.is_decorative,0)=0 AND NOT EXISTS"
        " (SELECT 1 FROM body_image b WHERE b.mail_id=a.mail_id AND b.blob_hash=a.blob_hash"
        " AND a.content_id IS NOT NULL) ORDER BY a.ordinal",
        (mid,),
    ):
        result.append(("attachment", row["blob_hash"], row["filename"] or ""))
    return result


def _file_input(conn: sqlite3.Connection, kind: str, key: str, name: str, count: TokenCounter) -> FileInput:
    first = conn.execute(
        "SELECT filename FROM attachment WHERE blob_hash=? ORDER BY mail_id, ordinal LIMIT 1", (key,)
    ).fetchone()
    if first:
        name = first[0] or ""
    else:
        first_image = conn.execute(
            "SELECT mail_id FROM body_image WHERE blob_hash=? ORDER BY mail_id,seq LIMIT 1", (key,)
        ).fetchone()
        if first_image:
            name = next((n for _, h, n in _files(conn, first_image[0]) if h == key), name)
    raw = conn.execute("SELECT * FROM attachment_text WHERE blob_hash=?", (key,)).fetchone()
    att = conn.execute(
        "SELECT * FROM attachment_interpretation WHERE blob_hash=? AND status='done'", (key,)
    ).fetchone()
    img = conn.execute("SELECT * FROM image_text WHERE blob_hash=? AND status='done'", (key,)).fetchone()
    raw_text = raw["text_md"] if raw and raw["status"] == "done" else ""
    scan = att["scan_text"] if att else ""
    description = att["description"] if att else ""
    image_text = img["text_md"] if img else ""
    image_description = img["description"] if img else ""
    tokenizer = default_tokenizer()
    if kind == "image" or img:
        tokens = tokenizer.file_keyword_tokens(
            source_text("attachment_text", image_text), image_description, count
        )
        keywords = " ".join(dict.fromkeys(form for form, _ in tokens))
        return FileInput("image", key, name, image_description, image_text, keywords, "image_text", tokens)
    tokens = tokenizer.file_keyword_tokens(
        source_text("attachment_text", raw_text or scan), description, count
    )
    keywords = " ".join(dict.fromkeys(form for form, _ in tokens))
    return FileInput(
        "attachment",
        key,
        name,
        description,
        raw_text or scan,
        keywords,
        "attachment_text" if raw_text else "scan_text",
        tokens,
    )


def _source(
    kind: str,
    key: str,
    state: str,
    part: str,
    content: str,
    title: str,
    summary: str,
    relations: list[str],
    count: TokenCounter,
    keywords: tuple[str, str, str] | None = None,
    *,
    short: bool = False,
    grams: str = "",
) -> Source:
    prefix, suffix = context_lines(clean_text(title), clean_text(summary), relations, count)
    spans = [] if short else index_spans(part, content, count)
    return Source(kind, key, state, part, content, prefix, suffix, spans, keywords, grams)


def _mail_source(
    conn: sqlite3.Connection,
    mid: int,
    state: str,
    count: TokenCounter,
    cache: FileCache,
) -> tuple[Source | None, list[FileInput]]:
    row = conn.execute(
        "SELECT m.subject, b.new_body_md, b.signature_md, t.title, mi.summary"
        " FROM mail m JOIN mail_body b ON b.mail_id=m.id"
        " LEFT JOIN thread_member tm ON tm.mail_id=m.id LEFT JOIN thread t ON t.id=tm.thread_id"
        " LEFT JOIN mail_interpretation mi ON mi.mail_id=m.id AND mi.status='done' WHERE m.id=?",
        (mid,),
    ).fetchone()
    if row is None:
        return None, []
    refs = _files(conn, mid)
    keyword_files: list[str] = []
    file_tokens: list[tuple[str, str]] = []
    tokenizer = default_tokenizer()
    files: list[FileInput] = []
    for kind, key, name in refs:
        if (kind, key) not in cache:
            cache[(kind, key)] = _file_input(conn, kind, key, name, count)
        value = cache[(kind, key)]
        files.append(value)
        file_tokens.extend(tokenizer.analyze(name))
        file_tokens.extend(value.keyword_tokens)
        # 이름은 추출 실패 첨부에도 남긴다. 원래 철자와 Kiwi 단어를 함께 검색한다.
        keyword_files.append(
            " ".join(dict.fromkeys([name, *default_tokenizer()(name).split(), *value.keywords.split()]))
        )
    body = without_signature(row["new_body_md"], row["signature_md"])
    plain = plain_text(body)
    relations = [
        str(r[0])
        for r in conn.execute(
            "SELECT relation FROM file_relation WHERE mail_id=? AND status='done'"
            " ORDER BY CASE kind WHEN 'image' THEN 0 ELSE 1 END, seq",
            (mid,),
        )
    ]
    return _source(
        "mail",
        str(mid),
        state,
        "mail_body",
        source_text("mail_body", row["new_body_md"], signature=row["signature_md"]),
        row["title"] or row["subject"] or "",
        row["summary"] or "",
        relations,
        count,
        (row["subject"] or "", plain, " ".join(keyword_files)),
        short=is_short_reply(plain, bool(refs)),
        grams=gram_field([*tokenizer.analyze(row["subject"] or ""), *tokenizer.analyze(plain), *file_tokens]),
    ), files


def _file_source(value: FileInput, state: str, count: TokenCounter) -> Source:
    label = "이미지" if value.kind == "image" else "첨부"
    return _source(
        value.kind,
        value.key,
        state,
        value.part,
        source_text(value.part, value.text, description=value.description),
        f"{label}: {value.name}",
        "" if value.kind == "image" else value.description,
        [],
        count,
    )


def _matches_index(conn: sqlite3.Connection, source: Source, fingerprint: str) -> bool:
    if source.fingerprint != fingerprint:
        return False
    # 청크 사이 공백만 바뀌면 벡터 글과 지문은 같아도 뒤 청크의 위치는 옮겨진다.
    positions = conn.execute(
        "SELECT seq,part,start,end FROM index_chunk WHERE owner_kind=? AND owner_key=? ORDER BY seq",
        (source.kind, source.key),
    )
    return [tuple(r) for r in positions] == [
        (seq, source.part, start, end) for seq, (start, end) in enumerate(source.spans)
    ]


def chunk_text(conn: sqlite3.Connection, chunk_id: int, *, count_tokens: TokenCounter | None = None) -> str:
    """현재 원천으로 머리말 포함 벡터 텍스트를 조립한다. 낡은 위치는 StaleChunk다.

    기본 토큰 계산은 고정 모델의 로컬 토크나이저만 쓴다(GPU·외부 통신 없음).
    시험이나 이미 로드한 모델은 같은 모델의 count_tokens를 주입할 수 있다.
    """
    row = conn.execute(
        "SELECT c.*, s.input_hash FROM index_chunk c JOIN index_source s"
        " ON s.owner_kind=c.owner_kind AND s.owner_key=c.owner_key WHERE c.id=?",
        (chunk_id,),
    ).fetchone()
    if row is None:
        raise KeyError(chunk_id)
    count = count_tokens if count_tokens is not None else model_counter(row["embed_model"])
    kind, key = row["owner_kind"], row["owner_key"]
    source: Source | None = None
    if kind == "mail":
        source, _ = _mail_source(conn, int(key), "", count, {})
    else:
        # 본문 이미지의 대체 파일 이름도 색인 때와 같은 첫 메일·본문 순서로 고른다.
        refs = conn.execute(
            "SELECT mail_id FROM attachment WHERE blob_hash=? UNION"
            " SELECT mail_id FROM body_image WHERE blob_hash=? ORDER BY mail_id",
            (key, key),
        )
        for ref in refs:
            match = next(((k, name) for k, h, name in _files(conn, ref[0]) if h == key), None)
            if match:
                value = _file_input(conn, match[0], key, match[1], count)
                if value.kind == kind:
                    source = _file_source(value, "", count)
                    break
    if source is None or not _matches_index(conn, source, row["input_hash"]):
        raise StaleChunk("원천이 바뀌었습니다. 다시 색인이 필요합니다")
    return vector_text(source.prefix, source.content[row["start"] : row["end"]], source.suffix)


class IndexJob:
    kind = INDEX

    def __init__(
        self,
        embedding: Embedding,
        mail_state: MailState,
        pin_model: PinModel,
        lease: GpuLease,
        tokenize: Callable[[str], str] | None = None,
        batch_size: int = 50,
    ) -> None:
        if batch_size < 1:
            raise ValueError("묶음 크기는 양수여야 한다")
        self.embedding, self.mail_state, self.pin_model = embedding, mail_state, pin_model
        self.lease, self.tokenize, self.batch_size = lease, tokenize or default_tokenizer(), batch_size
        # 실행 중 원천은 고정된다. 완료·실패·일시정지 뒤에는 목록을 버린다.
        self._plan: list[tuple[tuple[str, str], Source | None, sqlite3.Row | None]] | None = None

    def finish(self) -> None:
        self._plan = None
        self.lease.release("embedding")

    def sources(self, conn: sqlite3.Connection) -> dict[tuple[str, str], Source]:
        result: dict[tuple[str, str], Source] = {}
        files: dict[tuple[str, str], tuple[FileInput, str]] = {}
        cache: FileCache = {}
        for row in conn.execute("SELECT mail_id FROM mail_body ORDER BY mail_id"):
            mid = int(row[0])
            state = self.mail_state(conn, mid)
            if state not in ELIGIBLE:
                continue
            state = str(state)
            source, values = _mail_source(conn, mid, state, self.embedding.count_tokens, cache)
            if source is None:
                continue
            result[("mail", str(mid))] = source
            for value in values:
                if (value.kind == "image" and value.description) or (
                    value.kind == "attachment" and value.text.strip()
                ):
                    owner = value.kind, value.key
                    previous = files.get(owner)
                    effective = (
                        "indexed" if state == "indexed" or (previous and previous[1] == "indexed") else state
                    )
                    files[owner] = value, effective
        for owner, (value, state) in files.items():
            result[owner] = _file_source(value, state, self.embedding.count_tokens)
        return result

    def run_batch(self, ctx: BatchContext, cursor: Any | None) -> BatchResult:
        self.pin_model(ctx.conn, self.embedding.model_name, self.embedding.dimension)
        if self._plan is None:
            self._plan = self._changes(ctx.conn)
        selected, rest = self._plan[: self.batch_size], self._plan[self.batch_size :]
        writes: list[Source] = []
        for owner, source, old in selected:
            if source is not None and old is not None and _matches_index(ctx.conn, source, old["input_hash"]):
                ctx.conn.execute(
                    "UPDATE chunk_vec SET triage_state=? WHERE chunk_id IN"
                    " (SELECT id FROM index_chunk WHERE owner_kind=? AND owner_key=?)",
                    (source.state, *owner),
                )
                ctx.conn.execute(
                    "UPDATE index_source SET triage_state=? WHERE owner_kind=? AND owner_key=?",
                    (source.state, *owner),
                )
                continue
            self._delete(ctx.conn, owner)
            if source is not None:
                writes.append(source)
        if any(source.texts for source in writes):
            # GPU는 실제로 임베딩할 때만 받는다. 바뀐 것이 없는 1시간 작업이 Ollama 모델을 내리지 않게 한다.
            self.lease.acquire("embedding")
        self._write(ctx.conn, writes)
        if not rest:
            self._compact_keywords(ctx.conn)
        self._plan = rest
        return BatchResult(None, len(selected), not rest)

    def _changes(
        self, conn: sqlite3.Connection
    ) -> list[tuple[tuple[str, str], Source | None, sqlite3.Row | None]]:
        sources = self.sources(conn)
        previous = {(r["owner_kind"], r["owner_key"]): r for r in conn.execute("SELECT * FROM index_source")}
        if any(row["embed_model"] != self.embedding.model_name for row in previous.values()):
            raise ModelMismatch("기존 색인의 임베딩 모델이 다르다. 색인을 처음부터 다시 만들어야 한다")
        changes: list[tuple[tuple[str, str], Source | None, sqlite3.Row | None]] = []
        for owner, candidate in sources.items():
            old = previous.get(owner)
            if (
                old is None
                or not _matches_index(conn, candidate, old["input_hash"])
                or old["triage_state"] != candidate.state
            ):
                changes.append((owner, candidate, old))
        changes.extend((owner, None, old) for owner, old in previous.items() if owner not in sources)
        return changes

    @staticmethod
    def _delete(conn: sqlite3.Connection, owner: tuple[str, str]) -> None:
        conn.execute(
            "DELETE FROM chunk_vec WHERE chunk_id IN"
            " (SELECT id FROM index_chunk WHERE owner_kind=? AND owner_key=?)",
            owner,
        )
        conn.execute("DELETE FROM index_source WHERE owner_kind=? AND owner_key=?", owner)
        if owner[0] == "mail":
            conn.execute("UPDATE fts_doc SET live=0 WHERE mail_id=? AND live=1", (int(owner[1]),))

    def _write_keywords(
        self, conn: sqlite3.Connection, mid: int, keywords: tuple[str, str, str], grams: str
    ) -> None:
        doc = conn.execute("INSERT INTO fts_doc(mail_id,live) VALUES (?,1)", (mid,))
        conn.execute(
            "INSERT INTO mail_fts(rowid, subject, body, attachments, grams) VALUES (?,?,?,?,?)",
            (doc.lastrowid, self.tokenize(keywords[0]), self.tokenize(keywords[1]), keywords[2], grams),
        )

    def _compact_keywords(self, conn: sqlite3.Connection) -> None:
        rebuild = conn.execute("SELECT 1 FROM search_keyword_rebuild").fetchone() is not None
        live, dead = conn.execute(
            "SELECT COALESCE(sum(live),0), COALESCE(sum(1-live),0) FROM fts_doc"
        ).fetchone()
        if not rebuild and dead * 5 <= live:
            return
        mids = [
            int(r[0])
            for r in conn.execute(
                "SELECT owner_key FROM index_source WHERE owner_kind='mail'"
                " ORDER BY CAST(owner_key AS INTEGER)"
                if rebuild
                else "SELECT mail_id FROM fts_doc WHERE live=1 ORDER BY mail_id"
            )
        ]
        conn.execute("INSERT INTO mail_fts(mail_fts) VALUES ('delete-all')")
        conn.execute("DELETE FROM fts_doc")
        cache: FileCache = {}
        for mid in mids:
            source, _ = _mail_source(conn, mid, "", self.embedding.count_tokens, cache)
            if source is not None and source.keywords is not None:
                self._write_keywords(conn, mid, source.keywords, source.grams)
        conn.execute("DELETE FROM search_keyword_rebuild")

    def _write(self, conn: sqlite3.Connection, sources: list[Source]) -> None:
        texts = [t for source in sources for t in source.texts]
        vectors = iter(self.embedding.encode_documents(texts) if texts else [])
        for source in sources:
            self._write_one(conn, source, vectors)

    def _write_one(self, conn: sqlite3.Connection, source: Source, vectors: Iterator[list[float]]) -> None:
        conn.execute(
            "INSERT INTO index_source VALUES (?,?,?,?,?,?)",
            (source.kind, source.key, source.fingerprint, source.state, self.embedding.model_name, now_utc()),
        )
        for seq, ((start, end), text) in enumerate(zip(source.spans, source.texts, strict=True)):
            vector = next(vectors)
            norm = math.sqrt(sum(v * v for v in vector))
            if len(vector) != DIMENSION or not math.isfinite(norm) or abs(norm - 1) > 0.001:
                raise ValueError("임베딩은 정규화된 1024차원 유한 벡터여야 한다")
            chunk = conn.execute(
                "INSERT INTO index_chunk(owner_kind,owner_key,seq,part,start,end,token_count,embed_model)"
                " VALUES (?,?,?,?,?,?,?,?)",
                (
                    source.kind,
                    source.key,
                    seq,
                    source.part,
                    start,
                    end,
                    self.embedding.count_tokens(text),
                    self.embedding.model_name,
                ),
            )
            conn.execute(
                "INSERT INTO chunk_vec(chunk_id, embedding, owner_kind, triage_state) VALUES (?,?,?,?)",
                (chunk.lastrowid, sqlite_vec.serialize_float32(vector), source.kind, source.state),
            )
        if source.keywords is not None:
            self._write_keywords(conn, int(source.key), source.keywords, source.grams)
