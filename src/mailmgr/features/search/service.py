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
from mailmgr.features.search.adapters.kiwi import KiwiTokenizer
from mailmgr.features.search.domain.rules import (
    clean_text,
    context_lines,
    input_fingerprint,
    is_short_reply,
    split_chunks,
    vector_text,
    without_signature,
)

INDEX = "search.index"
ELIGIBLE = frozenset({"indexed", "record_only"})
MailState = Callable[[sqlite3.Connection, int], str | None]
PinModel = Callable[[sqlite3.Connection, str, int], None]


@dataclass(frozen=True)
class Source:
    kind: str
    key: str
    state: str
    texts: list[str]
    keywords: tuple[str, str, str] | None = None

    @property
    def fingerprint(self) -> str:
        return input_fingerprint(self.texts, self.keywords or ())


@dataclass(frozen=True)
class FileInput:
    kind: str
    key: str
    name: str
    description: str
    text: str
    keywords: str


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


def _file_input(conn: sqlite3.Connection, kind: str, key: str, name: str) -> FileInput:
    first = conn.execute(
        "SELECT filename FROM attachment WHERE blob_hash=? ORDER BY mail_id, ordinal LIMIT 1", (key,)
    ).fetchone()
    name = (first[0] or "") if first else name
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
    keywords = "\n".join([raw_text, scan, description, image_description, image_text])
    if kind == "image" or img:
        return FileInput("image", key, name, image_description, image_text, keywords)
    return FileInput("attachment", key, name, description, raw_text or scan, keywords)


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
        self.lease, self.tokenize, self.batch_size = lease, tokenize or KiwiTokenizer(), batch_size
        # 한 번의 실행(run) 동안 바뀐 소유 목록을 한 번만 계산한다. 작업 실행은 한 프로세스만 하므로
        # 실행 중에 입력 표가 바뀌지 않는다. 끝나면(완료·실패·일시정지) 버리고 다음 실행에서 다시 훑는다.
        self._plan: list[tuple[tuple[str, str], Source | None, sqlite3.Row | None]] | None = None

    def finish(self) -> None:
        self._plan = None
        self.lease.release("embedding")

    def _texts(self, title: str, summary: str, body: str, relations: list[str]) -> list[str]:
        count = self.embedding.count_tokens
        prefix, suffix = context_lines(clean_text(title), clean_text(summary), relations, count)
        return [vector_text(prefix, chunk, suffix) for chunk in split_chunks(clean_text(body), count)]

    def sources(self, conn: sqlite3.Connection) -> dict[tuple[str, str], Source]:
        result: dict[tuple[str, str], Source] = {}
        files: dict[tuple[str, str], tuple[FileInput, str]] = {}
        file_cache: dict[tuple[str, str], FileInput] = {}
        for row in conn.execute(
            "SELECT m.id, m.subject, b.new_body_md, b.signature_md, t.title, mi.summary"
            " FROM mail m JOIN mail_body b ON b.mail_id=m.id"
            " LEFT JOIN thread_member tm ON tm.mail_id=m.id LEFT JOIN thread t ON t.id=tm.thread_id"
            " LEFT JOIN mail_interpretation mi ON mi.mail_id=m.id AND mi.status='done' ORDER BY m.id"
        ):
            mid = int(row["id"])
            state = self.mail_state(conn, mid)
            if state not in ELIGIBLE:
                continue
            state = str(state)
            refs = _files(conn, mid)
            keyword_files: list[str] = []
            for kind, key, name in refs:
                cache_key = (kind, key)
                if cache_key not in file_cache:
                    file_cache[cache_key] = _file_input(conn, kind, key, name)
                value = file_cache[cache_key]
                keyword_files.append(f"{name}\n{value.keywords}")
                # 첨부된 이미지도 이미지 소유로 한 번만 저장한다.
                if (value.kind == "image" and value.description) or (
                    value.kind == "attachment" and value.text.strip()
                ):
                    owner = (value.kind, key)
                    previous = files.get(owner)
                    effective = (
                        "indexed" if state == "indexed" or (previous and previous[1] == "indexed") else state
                    )
                    files[owner] = value, effective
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
            texts = (
                []
                if is_short_reply(plain, bool(refs))
                else self._texts(row["title"] or row["subject"] or "", row["summary"] or "", body, relations)
            )
            result[("mail", str(mid))] = Source(
                "mail",
                str(mid),
                state,
                texts,
                (row["subject"] or "", plain, plain_text("\n".join(keyword_files))),
            )
        for owner, (value, state) in files.items():
            label = "이미지" if value.kind == "image" else "첨부"
            if value.kind == "image":
                # 설명과 그림 속 글자는 모두 내용이다. 긴 설명도 청크로 나눠 보존한다.
                texts = self._texts(f"{label}: {value.name}", "", value.description + "\n" + value.text, [])
            else:
                texts = self._texts(f"{label}: {value.name}", value.description, value.text, [])
            result[owner] = Source(*owner, state, texts)
        return result

    def run_batch(self, ctx: BatchContext, cursor: Any | None) -> BatchResult:
        self.lease.acquire("embedding")
        self.pin_model(ctx.conn, self.embedding.model_name, self.embedding.dimension)
        if self._plan is None:
            self._plan = self._changes(ctx.conn)
        selected, rest = self._plan[: self.batch_size], self._plan[self.batch_size :]
        writes: list[Source] = []
        for owner, source, old in selected:
            if source is not None and old is not None and old["input_hash"] == source.fingerprint:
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
        self._write(ctx.conn, writes)
        # 묶음이 커밋된 뒤에만 남은 목록으로 넘어간다. 예외가 나면 실행이 끝나고 목록을 버린다.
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
                or old["input_hash"] != candidate.fingerprint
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
            conn.execute("DELETE FROM mail_fts WHERE rowid=?", (int(owner[1]),))

    def _write(self, conn: sqlite3.Connection, sources: list[Source]) -> None:
        # 묶음의 모든 청크를 한 번에 임베딩한다(소유마다 따로 부르면 GPU 묶음이 1~2개로 작아진다).
        texts = [t for s in sources for t in s.texts]
        vectors = iter(self.embedding.encode_documents(texts) if texts else [])
        for source in sources:
            self._write_one(conn, source, vectors)

    def _write_one(self, conn: sqlite3.Connection, source: Source, vectors: Iterator[list[float]]) -> None:
        conn.execute(
            "INSERT INTO index_source VALUES (?,?,?,?,?,?)",
            (source.kind, source.key, source.fingerprint, source.state, self.embedding.model_name, now_utc()),
        )
        for seq, text in enumerate(source.texts):
            vector = next(vectors)
            norm = math.sqrt(sum(v * v for v in vector))
            if len(vector) != DIMENSION or not math.isfinite(norm) or abs(norm - 1) > 0.001:
                raise ValueError("임베딩은 정규화된 1024차원 유한 벡터여야 한다")
            chunk = conn.execute(
                "INSERT INTO index_chunk(owner_kind, owner_key, seq, text, token_count, embed_model)"
                " VALUES (?,?,?,?,?,?)",
                (
                    source.kind,
                    source.key,
                    seq,
                    text,
                    self.embedding.count_tokens(text),
                    self.embedding.model_name,
                ),
            )
            conn.execute(
                "INSERT INTO chunk_vec(chunk_id, embedding, owner_kind, triage_state) VALUES (?,?,?,?)",
                (chunk.lastrowid, sqlite_vec.serialize_float32(vector), source.kind, source.state),
            )
        if source.keywords is not None:
            conn.execute(
                "INSERT INTO mail_fts(rowid, subject, body, attachments) VALUES (?,?,?,?)",
                (int(source.key), *(self.tokenize(x) for x in source.keywords)),
            )
