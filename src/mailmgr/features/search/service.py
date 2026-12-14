"""소유마다 입력을 비교하고 벡터·키워드·진행 위치를 같은 묶음에 저장한다."""

from __future__ import annotations

import hashlib
import json
import math
import sqlite3
from collections.abc import Callable, Collection, Iterator, Sequence
from dataclasses import dataclass, field, replace
from itertools import batched, groupby
from typing import Any

import sqlite_vec  # type: ignore[import-untyped]

from mailmgr.core.embedding import BATCH_SIZE, DIMENSION, Embedding, ModelMismatch
from mailmgr.core.events import (
    ATTACHMENT_TEXT_READY,
    MAIL_INTERPRETED,
    MAIL_NORMALIZED,
    MAIL_PURGED,
    MAIL_TRIAGED,
    mark_done,
    unfinished,
)
from mailmgr.core.file_skip import EMPTY_SKIP, SkipRule
from mailmgr.core.jobs import BatchContext, BatchResult, GpuLease, NeedsPreparation, call_with_stop
from mailmgr.core.jobs.gpu import GpuInterrupted
from mailmgr.core.markdown.text import plain_text
from mailmgr.core.store import now_utc
from mailmgr.features.search.adapters.kiwi import default_tokenizer
from mailmgr.features.search.adapters.tokens import model_counter
from mailmgr.features.search.domain import rules
from mailmgr.features.search.domain.filenames import (
    filename_input_hash,
    filename_key,
    filename_vector_text,
    name_chunks,
    spaced_name,
)
from mailmgr.features.search.domain.grams import gram_field, split_gram_fields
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
from mailmgr.features.search.domain.threads import thread_input_hash, thread_vector_text
from mailmgr.features.search.people import person_changes, sync_people
from mailmgr.features.search.quotes import QUOTE_LABEL, QuoteBlock, quote_blocks, quote_text

INDEX = "search.index"
ELIGIBLE = frozenset({"indexed", "record_only"})
MailState = Callable[[sqlite3.Connection, int], str | None]
PinModel = Callable[[sqlite3.Connection, str, int], None]
INDEX_TYPES = frozenset({MAIL_NORMALIZED, MAIL_TRIAGED, MAIL_INTERPRETED, ATTACHMENT_TEXT_READY, MAIL_PURGED})
KEYWORD_COLUMNS = ("subject", "body", "attachments", "grams", "file_grams")
# 키워드 행이 없는 메일을 원천에서 다시 만들 때 한 트랜잭션에 넣는 메일 수. 묶음 사이마다 멈출 수 있다.
KEYWORD_FILL = 64


def _raw_hash(*parts: Any) -> str:
    active_rules = (
        rules.MAIL_KEYWORD_POS,
        tuple(sorted(rules.ATTACHMENT_KEYWORD_POS)),
        rules.ATTACHMENT_KEYWORDS,
        rules.ATTACHMENT_TOKENS,
    )
    payload = json.dumps([1, active_rules, *parts], ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def indexing_pending() -> tuple[str, tuple[Any, ...]]:
    predicate, args = unfinished(INDEX, INDEX_TYPES, _raw_hash("pipeline"))
    return (
        "(" + predicate + ") OR (EXISTS"  # noqa: S608
        " (SELECT 1 FROM mail_body b WHERE b.mail_id=m.id)"
        " AND NOT EXISTS (SELECT 1 FROM index_source i WHERE i.owner_kind='mail'"
        " AND i.owner_key=CAST(m.id AS TEXT)))",
        args,
    )


def indexing_cleanup() -> tuple[str, tuple[Any, ...]]:
    return (
        "EXISTS (SELECT 1 FROM index_source i WHERE i.owner_kind='mail' AND i.owner_key=CAST(m.id AS TEXT))",
        (),
    )


def clear_index(conn: sqlite3.Connection) -> None:
    """검색 소유 표만 비운다. 호출자의 트랜잭션에 참여한다."""
    conn.execute("INSERT INTO mail_fts(mail_fts) VALUES ('delete-all')")
    conn.execute("INSERT INTO filename_fts(filename_fts) VALUES ('delete-all')")
    conn.execute("DELETE FROM job_mail_done WHERE stage=?", (INDEX,))
    for table in (
        "chunk_vec",
        "index_chunk",
        "index_source",
        "fts_doc",
        "search_keyword_rebuild",
        "filename_vec",
        "filename_index",
    ):
        conn.execute(f"DELETE FROM {table}")  # noqa: S608 - 고정된 검색 표 목록
    if _has_thread_index(conn):
        conn.execute("DELETE FROM thread_vec")
        conn.execute("DELETE FROM thread_index")
    if _has_person_index(conn):
        conn.execute("INSERT INTO person_fts(person_fts) VALUES ('delete-all')")
        conn.execute("DELETE FROM person_vec")
        conn.execute("DELETE FROM person_index")


def _has_raw_input_column(conn: sqlite3.Connection) -> bool:
    return any(row[1] == "raw_input_hash" for row in conn.execute("PRAGMA table_info(index_source)"))


def _has_filename_index(conn: sqlite3.Connection) -> bool:
    """검색 마이그레이션 v7 전 저장소는 이름 색인 없이 색인한다."""
    return conn.execute("SELECT 1 FROM sqlite_master WHERE name='filename_index'").fetchone() is not None


def _has_person_index(conn: sqlite3.Connection) -> bool:
    """검색 마이그레이션 v11 전 저장소는 주소록 색인 없이 색인한다."""
    return conn.execute("SELECT 1 FROM sqlite_master WHERE name='person_index'").fetchone() is not None


def _has_file_grams(conn: sqlite3.Connection) -> bool:
    """검색 마이그레이션 v6 전 저장소는 지금 칸 구성의 키워드 표가 없어 다시 채우지 않는다."""
    return any(row[1] == "file_grams" for row in conn.execute("PRAGMA table_info(mail_fts)"))


def _has_thread_index(conn: sqlite3.Connection) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE name='thread_index'").fetchone() is not None


def _thread_inputs(conn: sqlite3.Connection) -> dict[int, list[str]]:
    inputs = {
        int(tid): [title or "", summary]
        for tid, title, summary in conn.execute(
            "SELECT c.thread_id,t.title,c.summary FROM thread_card c JOIN thread t ON t.id=c.thread_id"
            " WHERE c.status='done' AND c.method='llm' ORDER BY c.thread_id"
        )
    }
    for tid, line in conn.execute(
        "SELECT cm.thread_id,cm.line FROM thread_card_mail cm"
        " JOIN thread_card c ON c.thread_id=cm.thread_id JOIN mail m ON m.id=cm.mail_id"
        " WHERE c.status='done' AND c.method='llm'"
        " ORDER BY cm.thread_id,COALESCE(m.sent_at,m.received_at,m.created_at),m.id"
    ):
        inputs[int(tid)].append(line)
    return inputs


@dataclass(frozen=True)
class _PreparedThreads:
    inputs: dict[int, list[str]]
    existing: dict[int, str]
    fresh: dict[int, tuple[str, list[float]]]


KeywordRow = tuple[str, ...]  # KEYWORD_COLUMNS 순서의 토큰 글


@dataclass(frozen=True)
class _KeywordState:
    live: dict[int, int]  # 메일 번호 → 살아 있는 키워드 행 번호. 다시 색인한 메일은 번호가 바뀐다.
    dead: int
    rebuild: bool


@dataclass(frozen=True)
class _PreparedKeywords:
    state: _KeywordState | None  # 준비할 때 본 키워드 표. 저장할 때 달라졌으면 다시 준비한다.
    fill: dict[int, KeywordRow] = field(default_factory=dict)  # 먼저 채울, 키워드 행이 없는 메일
    rows: dict[int, KeywordRow] | None = None  # 이번 묶음 뒤 키워드 표 전체. None이면 다시 채우지 않는다.


@dataclass(frozen=True)
class FilenameTarget:
    key: str
    name: str
    text: str
    input_hash: str


def _checked_vector(vector: list[float]) -> list[float]:
    norm = math.sqrt(sum(v * v for v in vector))
    if len(vector) != DIMENSION or not math.isfinite(norm) or abs(norm - 1) > 0.001:
        raise ValueError("임베딩은 정규화된 1024차원 유한 벡터여야 한다")
    return vector


class StaleChunk(ValueError):
    """원천이 바뀌어 저장된 위치를 다시 색인해야 한다."""


@dataclass(frozen=True)
class Chunk:
    part: str
    start: int
    end: int
    text: str


@dataclass(frozen=True)
class Source:
    kind: str
    key: str
    state: str
    chunks: list[Chunk]
    keywords: tuple[str, str, str] | None = None
    grams: str = ""
    raw_input_hash: str = ""
    file_grams: str = ""

    @property
    def texts(self) -> list[str]:
        return [chunk.text for chunk in self.chunks]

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


def _has_archive_view(conn: sqlite3.Connection) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='view' AND name='content_archive_member'"
        ).fetchone()
        is not None
    )


def _archive_label(archive_name: str | None, member_path: str) -> str:
    return f"{archive_name} / {member_path}" if archive_name else member_path


def _file_raw_input(
    conn: sqlite3.Connection,
    kind: str,
    key: str,
    name: str,
    names: FileNames | None = None,
    *,
    skipped: Collection[str] = (),
) -> tuple[str, str, str, str, str, str]:
    first_name = names.get(key) if names is not None else None
    if names is None:
        first = conn.execute(
            "SELECT filename FROM content_attachment WHERE blob_hash=? ORDER BY mail_id, ordinal LIMIT 1",
            (key,),
        ).fetchone()
        first_name = (first[0] or "") if first else None
        if first_name is None and _has_archive_view(conn):
            arc = conn.execute(
                "SELECT a.filename, m.path FROM content_archive_member m"
                " JOIN attachment a ON a.id=m.attachment_id"
                " WHERE m.member_hash=? AND m.status='ok'"
                " ORDER BY m.mail_id, m.attachment_id, m.ordinal LIMIT 1",
                (key,),
            ).fetchone()
            if arc is not None:
                first_name = _archive_label(arc["filename"], str(arc["path"]))
    if first_name is not None:
        name = first_name
    else:
        first_image = conn.execute(
            "SELECT mail_id FROM content_body_image WHERE blob_hash=? ORDER BY mail_id,seq LIMIT 1", (key,)
        ).fetchone()
        if first_image:
            name = next((n for _, h, n in _files(conn, first_image[0]) if h == key), name)
    if key in skipped:
        if kind == "image":
            return "image", key, name, "", "", "image_text"
        return "attachment", key, name, "", "", "attachment_text"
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
    summary = conn.execute(
        "SELECT summary FROM image_summary WHERE blob_hash=? AND status='done'", (key,)
    ).fetchone()
    if summary:
        image_description = f"{summary[0]}\n{image_description}"
    if kind == "image" or img:
        return "image", key, name, image_description, image_text, "image_text"
    return (
        "attachment",
        key,
        name,
        description,
        raw_text or scan,
        "attachment_text" if raw_text else "scan_text",
    )


FileCache = dict[tuple[str, str], FileInput]
FileNames = dict[str, str]


def _file_names(conn: sqlite3.Connection) -> FileNames:
    """해시마다 가장 먼저 등장한 파일 이름. 해시마다 첨부 전체를 다시 훑지 않는다."""
    result: FileNames = {}
    for digest, name in conn.execute(
        "SELECT blob_hash,filename FROM content_attachment WHERE blob_hash IS NOT NULL"
        " ORDER BY mail_id,ordinal"
    ):
        result.setdefault(digest, name or "")
    if _has_archive_view(conn):
        for digest, arc_name, path in conn.execute(
            "SELECT m.member_hash, a.filename, m.path FROM content_archive_member m"
            " JOIN attachment a ON a.id=m.attachment_id"
            " WHERE m.status='ok' AND m.member_hash IS NOT NULL"
            " ORDER BY m.mail_id, m.attachment_id, m.ordinal"
        ):
            result.setdefault(str(digest), _archive_label(arc_name, str(path)))
    return result


def _files(conn: sqlite3.Connection, mid: int) -> list[tuple[str, str, str]]:
    """interpretation.mail_files와 같은 선택 규칙을 SQL로 구현한다(선택된 압축 안 파일 포함)."""
    result: list[tuple[str, str, str]] = []
    for row in conn.execute(
        "SELECT b.blob_hash, a.filename FROM content_body_image b"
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
    if _has_archive_view(conn):
        for row in conn.execute(
            "SELECT m.member_hash, a.filename, m.path, i.status AS img_status"
            " FROM content_archive_member m"
            " JOIN attachment a ON a.id=m.attachment_id"
            " LEFT JOIN image i ON i.blob_hash=m.member_hash"
            " WHERE m.mail_id=? AND m.status='ok' AND m.member_hash IS NOT NULL"
            " AND COALESCE(i.is_decorative,0)=0"
            " ORDER BY m.attachment_id, m.ordinal",
            (mid,),
        ):
            kind = "image" if row["img_status"] is not None else "attachment"
            result.append((kind, str(row["member_hash"]), _archive_label(row["filename"], str(row["path"]))))
    return result


def _file_input(
    conn: sqlite3.Connection,
    kind: str,
    key: str,
    name: str,
    count: TokenCounter,
    names: FileNames | None = None,
    *,
    skipped: Collection[str] = (),
) -> FileInput:
    kind, key, name, description, content, part = _file_raw_input(
        conn, kind, key, name, names, skipped=skipped
    )
    tokenizer = default_tokenizer()
    tokens = tokenizer.file_keyword_tokens(source_text("attachment_text", content), description, count)
    keywords = " ".join(dict.fromkeys(form for form, _ in tokens))
    return FileInput(kind, key, name, description, content, keywords, part, tokens)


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
    raw_input_hash: str = "",
    file_grams: str = "",
    quotes: tuple[QuoteBlock, ...] = (),
) -> Source:
    prefix, suffix = context_lines(clean_text(title), clean_text(summary), relations, count)
    spans = [] if short else index_spans(part, content, count)
    chunks = [
        Chunk(part, start, end, vector_text(prefix, content[start:end], suffix)) for start, end in spans
    ]
    offset = 0
    for quote in quotes:
        header = vector_text(QUOTE_LABEL, quote.header)
        # 제목·요약이 300토큰을 채워도 인용 표지와 머리글을 위한 자리를 남긴다.
        quote_prefix, _ = context_lines(prefix, header, [], count, limit=400)
        start_of_body = offset + (len(quote.header) + 1 if quote.header else 0)
        chunks.extend(
            Chunk(
                "quote",
                start_of_body + start,
                start_of_body + end,
                vector_text(quote_prefix, quote.body[start:end]),
            )
            for start, end in index_spans("quote", quote.body, count)
        )
        offset += len(quote.text) + 2  # 정본 인용 글에서 블록 사이의 빈 줄
    return Source(kind, key, state, chunks, keywords, grams, raw_input_hash, file_grams)


def _mail_input_hash(
    mid: int,
    row: sqlite3.Row,
    relations: list[str],
    files: list[tuple[str, str, str, str, str, str]],
    quotes: tuple[QuoteBlock, ...],
) -> str:
    # 인용이 없는 메일의 기존 요약값은 유지한다.
    return _raw_hash(
        "mail",
        mid,
        "",
        row["subject"],
        row["new_body_md"],
        row["signature_md"],
        row["title"],
        row["summary"],
        relations,
        files,
        *(("quote", quotes) if quotes else ()),
        *(("restored",) if row["is_restored"] else ()),
    )


def _mail_raw_hash(
    conn: sqlite3.Connection,
    mid: int,
    names: FileNames,
    quotes: tuple[QuoteBlock, ...] | None = None,
    *,
    skipped: Collection[str] = (),
) -> tuple[str, list[tuple[str, str, str, str, str, str]]] | None:
    row = conn.execute(
        "SELECT m.subject, m.is_restored, b.new_body_md, b.signature_md, t.title, mi.summary"
        " FROM mail m JOIN mail_body b ON b.mail_id=m.id"
        " LEFT JOIN thread_member tm ON tm.mail_id=m.id LEFT JOIN thread t ON t.id=tm.thread_id"
        " LEFT JOIN mail_interpretation mi ON mi.mail_id=m.id AND mi.status='done' WHERE m.id=?",
        (mid,),
    ).fetchone()
    if row is None:
        return None
    file_inputs = [
        _file_raw_input(conn, kind, key, name, names, skipped=skipped)
        for kind, key, name in _files(conn, mid)
    ]
    if quotes is None:
        quotes = tuple(quote_blocks(conn, mid).get(mid, ()))
    relations = [
        str(r[0])
        for r in conn.execute(
            "SELECT relation FROM file_relation WHERE mail_id=? AND status='done' AND method='llm'"
            " ORDER BY CASE kind WHEN 'image' THEN 0 ELSE 1 END, seq",
            (mid,),
        )
    ]
    return _mail_input_hash(mid, row, relations, file_inputs, quotes), file_inputs


def _keyword_body(body: str, quotes: Sequence[QuoteBlock]) -> str:
    return plain_text(body + "\n\n" + quote_text(quotes)) if quotes else plain_text(body)


def _mail_source(
    conn: sqlite3.Connection,
    mid: int,
    state: str,
    count: TokenCounter,
    cache: FileCache,
    names: FileNames | None = None,
    quotes: tuple[QuoteBlock, ...] | None = None,
    *,
    skipped: Collection[str] = (),
) -> tuple[Source | None, list[FileInput]]:
    row = conn.execute(
        "SELECT m.subject, m.is_restored, b.new_body_md, b.signature_md, t.title, mi.summary"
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
    raw_file_inputs: list[tuple[str, str, str, str, str, str]] = []
    tokenizer = default_tokenizer()
    files: list[FileInput] = []
    for kind, key, name in refs:
        if (kind, key) not in cache:
            cache[(kind, key)] = _file_input(conn, kind, key, name, count, names, skipped=skipped)
        value = cache[(kind, key)]
        files.append(value)
        if row["is_restored"]:
            continue
        raw_file_inputs.append((value.kind, value.key, value.name, value.description, value.text, value.part))
        file_tokens.extend(tokenizer.analyze(name))
        file_tokens.extend(value.keyword_tokens)
        # 이름은 추출 실패 첨부에도 남긴다. 원래 철자와 Kiwi 단어를 함께 검색한다.
        keyword_files.append(
            " ".join(dict.fromkeys([name, *default_tokenizer()(name).split(), *value.keywords.split()]))
        )
    if quotes is None:
        quotes = tuple(quote_blocks(conn, mid).get(mid, ()))
    body = without_signature(row["new_body_md"], row["signature_md"])
    plain = plain_text(body)
    keyword_body = _keyword_body(body, quotes) if quotes else plain
    grams, file_grams = split_gram_fields(
        [*tokenizer.analyze(row["subject"] or ""), *tokenizer.analyze(keyword_body)], file_tokens
    )
    relations = [
        str(r[0])
        for r in conn.execute(
            "SELECT relation FROM file_relation WHERE mail_id=? AND status='done' AND method='llm'"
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
        (row["subject"] or "", keyword_body, " ".join(keyword_files)),
        short=not row["is_restored"] and is_short_reply(plain, bool(refs)),
        grams=grams,
        file_grams=file_grams,
        raw_input_hash=_mail_input_hash(mid, row, relations, raw_file_inputs, quotes),
        quotes=quotes,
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
        raw_input_hash=_raw_hash(
            "file", value.kind, value.key, value.name, value.description, value.text, value.part
        ),
    )


def _unchanged(conn: sqlite3.Connection, source: Source | None, old: sqlite3.Row | None) -> bool:
    """벡터와 키워드 행을 그대로 두고 상태만 고치면 되는 소유인지."""
    return source is not None and old is not None and _matches_index(conn, source, old["input_hash"])


def _matches_index(conn: sqlite3.Connection, source: Source, fingerprint: str) -> bool:
    if source.fingerprint != fingerprint:
        return False
    # 청크 사이 공백만 바뀌면 벡터 글과 지문은 같아도 뒤 청크의 위치는 옮겨진다.
    positions = conn.execute(
        "SELECT seq,part,start,end FROM index_chunk WHERE owner_kind=? AND owner_key=? ORDER BY seq",
        (source.kind, source.key),
    )
    return [tuple(r) for r in positions] == [
        (seq, chunk.part, chunk.start, chunk.end) for seq, chunk in enumerate(source.chunks)
    ]


@dataclass
class ChunkTextCache:
    """한 요청 안에서만 공유한다. DB 변경을 발견하면 검증한 원천도 버린다."""

    revision: tuple[int, int] | None = None
    sources: dict[tuple[str, str, str], Source] = field(default_factory=dict)
    files: FileCache = field(default_factory=dict)


def chunk_text(
    conn: sqlite3.Connection,
    chunk_id: int,
    *,
    count_tokens: TokenCounter | None = None,
    cache: ChunkTextCache | None = None,
    skip: SkipRule | None = None,
    skipped: Collection[str] | None = None,
) -> str:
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
    seq = int(row["seq"])
    skip_set: Collection[str] = (
        skipped if skipped is not None else (skip.skipped_hashes(conn) if skip is not None else ())
    )
    cache_key = (kind, key, row["input_hash"])
    if cache is not None:
        revision = (conn.total_changes, conn.execute("PRAGMA data_version").fetchone()[0])
        if cache.revision != revision:
            cache.sources.clear()
            cache.files.clear()
            cache.revision = revision
        if cache_key in cache.sources:
            return cache.sources[cache_key].chunks[seq].text
    source: Source | None = None
    if kind == "mail":
        source, _ = _mail_source(
            conn, int(key), "", count, cache.files if cache is not None else {}, skipped=skip_set
        )
    else:
        if key in skip_set:
            raise StaleChunk("색인에서 뺀 형식입니다. 다시 색인이 필요합니다")
        # 본문 이미지의 대체 파일 이름도 색인 때와 같은 첫 메일·본문 순서로 고른다.
        has_arc = _has_archive_view(conn)
        if has_arc:
            refs = conn.execute(
                "SELECT mail_id FROM content_attachment WHERE blob_hash=? UNION"
                " SELECT mail_id FROM content_body_image WHERE blob_hash=? UNION"
                " SELECT mail_id FROM content_archive_member WHERE member_hash=? AND status='ok'"
                " ORDER BY mail_id",
                (key, key, key),
            )
        else:
            refs = conn.execute(
                "SELECT mail_id FROM content_attachment WHERE blob_hash=? UNION"
                " SELECT mail_id FROM content_body_image WHERE blob_hash=? ORDER BY mail_id",
                (key, key),
            )
        for ref in refs:
            match = next(((k, name) for k, h, name in _files(conn, ref[0]) if h == key), None)
            if match:
                value = _file_input(conn, match[0], key, match[1], count, skipped=skip_set)
                if value.kind == kind:
                    source = _file_source(value, "", count)
                    break
    if source is None or not _matches_index(conn, source, row["input_hash"]):
        raise StaleChunk("원천이 바뀌었습니다. 다시 색인이 필요합니다")
    if cache is not None:
        cache.sources[cache_key] = source
    return source.chunks[seq].text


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
        embed_slice: int = BATCH_SIZE,
        *,
        skip: SkipRule = EMPTY_SKIP,
    ) -> None:
        if batch_size < 1 or embed_slice < 1:
            raise ValueError("묶음 크기는 양수여야 한다")
        # 임베딩은 GPU에서 1초 안팎인 작은 묶음으로 나눠 사이마다 멈춤 요청을 확인한다.
        self.embed_slice = embed_slice
        self.embedding, self.mail_state, self.pin_model = embedding, mail_state, pin_model
        self.lease, self.tokenize, self.batch_size = lease, tokenize or default_tokenizer(), batch_size
        self.skip = skip
        self._skipped: frozenset[str] | None = None
        # 실행 중 원천은 고정된다. 완료·실패·일시정지 뒤에는 목록을 버린다.
        self._plan: list[tuple[tuple[str, str], Source | None, sqlite3.Row | None]] | None = None
        self._prepared_vectors: list[list[float]] | None = None
        self._prepared_names: dict[str, list[float]] | None = None
        self._prepared_people: dict[str, list[float]] | None = None
        self._prepared_threads: _PreparedThreads | None = None
        self._prepared_keywords: _PreparedKeywords | None = None
        # 여러 메일이 함께 쓰는 첨부를 채우기 묶음마다 다시 분석하지 않게 이어 쓴다.
        self._keyword_files: FileCache = {}
        self._revision = 0  # 실행 목록을 만들 때 본 마지막 메일 사건

    def finish(self) -> None:
        self._plan = None
        self._prepared_vectors = None
        self._prepared_names = None
        self._prepared_people = None
        self._prepared_threads = None
        self._prepared_keywords = None
        self._keyword_files = {}
        self._skipped = None
        self.lease.release("embedding")

    def _skipped_hashes(self, conn: sqlite3.Connection) -> frozenset[str]:
        if self._skipped is None:
            self._skipped = self.skip.skipped_hashes(conn)
        return self._skipped

    def sources(
        self,
        conn: sqlite3.Connection,
        mail_ids: set[int] | None = None,
        file_keys: set[tuple[str, str]] | None = None,
        *,
        quotes_by_mail: dict[int, list[QuoteBlock]] | None = None,
    ) -> dict[tuple[str, str], Source]:
        result: dict[tuple[str, str], Source] = {}
        files: dict[tuple[str, str], tuple[FileInput, str]] = {}
        cache: FileCache = {}
        names = _file_names(conn)
        if quotes_by_mail is None:
            quotes_by_mail = quote_blocks(conn)
        query = "SELECT mail_id FROM mail_body"
        args: tuple[Any, ...] = ()
        if mail_ids is not None and file_keys is None:
            query += " WHERE mail_id IN (" + ",".join("?" for _ in mail_ids) + ")"
            args = tuple(mail_ids)
        selected: list[tuple[int, str]] = []
        for row in conn.execute(query + " ORDER BY mail_id", args):
            mid = int(row[0])
            if (
                mail_ids is not None
                and mid not in mail_ids
                and (
                    file_keys is None
                    or not any((kind, key) in file_keys for kind, key, _ in _files(conn, mid))
                )
            ):
                continue
            state = self.mail_state(conn, mid)
            if state not in ELIGIBLE:
                continue
            selected.append((mid, str(state)))
        skipped = self._skipped_hashes(conn)
        for index, (mid, state) in enumerate(selected):
            if index % 64 == 0:
                self._prime_source_inputs(
                    conn, [item[0] for item in selected[index : index + 64]], quotes_by_mail
                )
            source, values = _mail_source(
                conn,
                mid,
                state,
                self.embedding.count_tokens,
                cache,
                names,
                tuple(quotes_by_mail.get(mid, ())),
                skipped=skipped,
            )
            if source is not None:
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

    def _prime_source_inputs(
        self, conn: sqlite3.Connection, ids: list[int], quotes_by_mail: dict[int, list[QuoteBlock]]
    ) -> None:
        """원격 어댑터가 있으면 실행 목록의 공통 입력을 묶어 보내 최근 결과 캐시를 채운다."""
        count_batch = getattr(self.embedding, "count_tokens_batch", None)
        analyze_batch = getattr(default_tokenizer(), "analyze_batch", None)
        if not callable(count_batch) and not callable(analyze_batch):
            return
        words: list[str] = []
        counts: list[str] = []
        marks = ",".join("?" for _ in ids)
        rows = conn.execute(
            "SELECT m.id,m.subject,b.new_body_md,b.signature_md,t.title,mi.summary FROM mail m"  # noqa: S608
            " JOIN mail_body b ON b.mail_id=m.id"
            " LEFT JOIN thread_member tm ON tm.mail_id=m.id LEFT JOIN thread t ON t.id=tm.thread_id"
            " LEFT JOIN mail_interpretation mi ON mi.mail_id=m.id AND mi.status='done'"
            f" WHERE m.id IN ({marks}) ORDER BY m.id",
            ids,
        )
        for row in rows:
            body = source_text("mail_body", row["new_body_md"], signature=row["signature_md"])
            quotes = quotes_by_mail.get(row["id"], ())
            plain = plain_text(
                without_signature(row["new_body_md"], row["signature_md"]) + "\n\n" + quote_text(quotes)
            )
            words.extend((row["subject"] or "", plain))
            prefix = "\n".join(
                text.strip()
                for text in (
                    clean_text(row["title"] or row["subject"] or ""),
                    clean_text(row["summary"] or ""),
                )
                if text.strip()
            )
            counts.extend((body, prefix, *(quote.body for quote in quotes)))
        if callable(analyze_batch):
            analyze_batch(list(dict.fromkeys(text for text in words if len(text) <= 20000)))
        if callable(count_batch):
            count_batch(list(dict.fromkeys(text for text in counts if len(text) <= 20000)))

    def _preload(self, *, weights: bool) -> None:
        """끊을 수 없는 모델 불러오기를 보조 스레드에서 하고, 멈춤 요청이 오면 기다리지 않고 바로 멈춘다.

        불러오기는 버리지 않는다(보조 스레드가 끝까지 읽어 두고 재개 때 쓴다). 그래서 항목 끊기와 달리
        유예 시간을 두지 않는다. 재시작 직후 불러오기는 토크나이저 약 4초, Kiwi 약 2초,
        가중치 약 6초가 걸린다.
        """
        preload = getattr(self.embedding, "preload", None)  # 선택: 미리 불러올 것이 없는 임베딩도 있다.
        preload_query = getattr(self.embedding, "preload_query", None)

        def load() -> None:
            if not weights:
                # 실행 목록의 키워드 분석기(Kiwi)도 처음 준비에 약 2초가 걸린다.
                default_tokenizer().preload()
                # 색인이 GPU 모델을 쓰는 동안 검색은 CPU 사본을 쓴다. 첫 검색이 사본 불러오기(약 4초)를
                # 기다리지 않게 색인을 시작할 때 미리 불러 둔다.
                if preload_query is not None:
                    preload_query()
            if preload is not None:
                preload(weights=weights)

        call_with_stop(load, self.lease.stop_requested, grace=0)

    def prepare_batch(self, ctx: BatchContext, cursor: Any | None) -> None:
        if self._plan is None:
            # 실행 목록을 만들며 토큰을 세므로 토크나이저를 먼저 불러온다.
            self._preload(weights=False)
            self._revision = int(
                ctx.conn.execute("SELECT COALESCE(MAX(event_id),0) FROM event_mail_revision").fetchone()[0]
            )
            self._plan = (
                self._scoped_changes(ctx.conn, set(ctx.params["mail_ids"]))
                if "mail_ids" in ctx.params
                else self._changes(ctx.conn)
            )
        if self._prepared_vectors is None:
            writes = [
                source
                for _, source, old in self._plan[: self.batch_size]
                if source is not None and not _unchanged(ctx.conn, source, old)
            ]
            self._prepared_vectors = self._embed([text for source in writes for text in source.texts])
        if len(self._plan) > self.batch_size:
            return
        if self._prepared_keywords is None:
            self._prepared_keywords = self._prepare_keywords(ctx.conn, self._plan)
        if self._prepared_keywords.fill:
            return
        if self._prepared_names is None and _has_filename_index(ctx.conn):
            # 마지막 묶음이면 실행 끝에 맞출 첨부 이름 벡터도 쓰기 트랜잭션 밖에서 미리 만든다.
            fresh = self._filename_changes(ctx.conn)[1]
            vectors = self._embed([target.text for target in fresh])
            self._prepared_names = {
                target.input_hash: vector for target, vector in zip(fresh, vectors, strict=True)
            }
        if self._prepared_people is None and _has_person_index(ctx.conn):
            # 주소록 사람 벡터도 마지막 묶음에서 쓰기 트랜잭션 밖에서 미리 만든다.
            people = person_changes(ctx.conn, self.embedding.model_name)[1]
            vectors = self._embed([person.text for person in people])
            self._prepared_people = {p.input_hash: v for p, v in zip(people, vectors, strict=True)}
        if _has_thread_index(ctx.conn):
            self._prepared_threads = self._prepare_threads(ctx.conn)

    def _embed(self, texts: list[str], *, check_stop: bool = True) -> list[list[float]]:
        if texts:
            # 가중치는 GPU 자리를 잡기 전에 CPU로 읽어 둔다. 자리를 잡은 뒤 GPU로 옮기기는 1초 안팎이다.
            self._preload(weights=True)
            self.lease.acquire("embedding")
        vectors: list[list[float]] = []
        for at in range(0, len(texts), self.embed_slice):
            # 멈춤 요청이 있으면 이 묶음의 결과를 쓰지 않고 멈춘다. 재개하면 이 묶음부터 다시 한다.
            if check_stop and self.lease.stop_requested():
                raise GpuInterrupted()
            vectors.extend(self.embedding.encode_documents(texts[at : at + self.embed_slice]))
        return vectors

    def _filename_targets(self, conn: sqlite3.Connection) -> dict[str, FilenameTarget]:
        """대상 메일(등재·기록 전용)의 본문 밖 첨부 이름. 같은 키는 가장 앞선 메일의 이름을 쓴다."""
        states: dict[int, bool] = {}
        names: dict[str, str] = {}
        for mid, filename in conn.execute(
            "SELECT a.mail_id,a.filename FROM content_attachment a JOIN mail_body b ON b.mail_id=a.mail_id"
            " WHERE a.is_inline=0 ORDER BY a.mail_id,a.ordinal"
        ):
            display = " ".join(str(filename or "").split())
            key = filename_key(display)
            if not key or key in names:
                continue
            if mid not in states:
                states[mid] = self.mail_state(conn, int(mid)) in ELIGIBLE
            if states[mid]:
                names[key] = display
        if _has_archive_view(conn):
            # 압축 안 파일은 상태 무관(nested·encrypted·not_selected 포함)으로 경로 마지막 부분을 넣는다.
            for mid, path in conn.execute(
                "SELECT m.mail_id, m.path FROM content_archive_member m"
                " JOIN mail_body b ON b.mail_id=m.mail_id"
                " ORDER BY m.mail_id, m.attachment_id, m.ordinal"
            ):
                leaf = str(path or "").rsplit("/", 1)[-1]
                display = " ".join(leaf.split())
                key = filename_key(display)
                if not key or key in names:
                    continue
                if mid not in states:
                    states[mid] = self.mail_state(conn, int(mid)) in ELIGIBLE
                if states[mid]:
                    names[key] = display
        count_batch = getattr(self.embedding, "count_tokens_batch", None)
        if callable(count_batch) and names:
            # 원격 어댑터면 이름 한 줄의 토큰 수를 한 번에 세어 최근 결과 캐시를 채운다.
            count_batch([filename_vector_text(name, lambda _text: 0) for name in names.values()])
        result: dict[str, FilenameTarget] = {}
        for key, name in names.items():
            text = filename_vector_text(name, self.embedding.count_tokens)
            result[key] = FilenameTarget(key, name, text, filename_input_hash(text))
        return result

    def _filename_changes(
        self, conn: sqlite3.Connection
    ) -> tuple[dict[str, FilenameTarget], list[FilenameTarget], dict[str, sqlite3.Row]]:
        """(대상, 새로 임베딩할 이름, 기존 행). 입력 지문이 같은 이름은 다시 만들지 않는다."""
        existing = {str(r["name_key"]): r for r in conn.execute("SELECT * FROM filename_index")}
        if any(row["embed_model"] != self.embedding.model_name for row in existing.values()):
            raise ModelMismatch("기존 색인의 임베딩 모델이 다르다. 색인을 처음부터 다시 만들어야 한다")
        targets = self._filename_targets(conn)
        fresh = [
            target
            for key, target in targets.items()
            if key not in existing or existing[key]["input_hash"] != target.input_hash
        ]
        return targets, fresh, existing

    def _sync_filenames(self, conn: sqlite3.Connection) -> None:
        """대상 이름 집합과 filename_index를 맞춘다. 바뀐 것이 있으면 키워드 표를 다시 채운다."""
        if not _has_filename_index(conn):
            return
        targets, fresh, existing = self._filename_changes(conn)
        removed = [row for key, row in existing.items() if key not in targets]
        prepared = self._prepared_names or {}
        self._prepared_names = None
        if not fresh and not removed:
            return
        missing = [target for target in fresh if target.input_hash not in prepared]
        if missing:
            # 준비 단계 뒤에 대상이 바뀐 드문 경우만 여기서 만든다(_write의 대체 경로와 같다).
            vectors = self._embed([target.text for target in missing], check_stop=False)
            prepared = {**prepared, **{t.input_hash: v for t, v in zip(missing, vectors, strict=True)}}
        for row in removed:
            conn.execute("DELETE FROM filename_vec WHERE filename_id=?", (row["id"],))
            conn.execute("DELETE FROM filename_index WHERE id=?", (row["id"],))
        for target in fresh:
            vector = _checked_vector(prepared[target.input_hash])
            old = existing.get(target.key)
            if old is not None:
                fid = int(old["id"])
                conn.execute(
                    "UPDATE filename_index SET name=?,input_hash=?,embed_model=?,indexed_at=? WHERE id=?",
                    (target.name, target.input_hash, self.embedding.model_name, now_utc(), fid),
                )
                conn.execute("DELETE FROM filename_vec WHERE filename_id=?", (fid,))
            else:
                inserted = conn.execute(
                    "INSERT INTO filename_index(name_key,name,input_hash,embed_model,indexed_at)"
                    " VALUES (?,?,?,?,?)",
                    (target.key, target.name, target.input_hash, self.embedding.model_name, now_utc()),
                ).lastrowid
                fid = int(inserted or 0)
            conn.execute(
                "INSERT INTO filename_vec(filename_id, embedding) VALUES (?,?)",
                (fid, sqlite_vec.serialize_float32(vector)),
            )
        # 내용 없는(contentless) FTS는 지울 때 원래 값이 필요하다. 이름 수가 작아 통째로 다시 채운다.
        conn.execute("INSERT INTO filename_fts(filename_fts) VALUES ('delete-all')")
        tokenizer = default_tokenizer()
        for fid, name in conn.execute("SELECT id,name FROM filename_index ORDER BY id").fetchall():
            spaced = spaced_name(name)
            words = " ".join(dict.fromkeys([*self.tokenize(spaced).split(), *name_chunks(name)]))
            conn.execute(
                "INSERT INTO filename_fts(rowid, words, grams) VALUES (?,?,?)",
                (fid, words, gram_field(tokenizer.analyze(spaced))),
            )

    def _sync_people(self, conn: sqlite3.Connection) -> None:
        if not _has_person_index(conn):
            return
        prepared = {key: _checked_vector(v) for key, v in (self._prepared_people or {}).items()}
        self._prepared_people = None
        sync_people(
            conn,
            self.embedding.model_name,
            prepared,
            lambda texts: [_checked_vector(v) for v in self._embed(texts, check_stop=False)],
            self.tokenize,
        )

    def _thread_hashes(self, conn: sqlite3.Connection) -> dict[int, str]:
        hashes: dict[int, str] = {}
        for tid, fingerprint, model in conn.execute(
            "SELECT thread_id,input_hash,embed_model FROM thread_index"
        ):
            if model != self.embedding.model_name:
                raise ModelMismatch("기존 색인의 임베딩 모델이 다르다. 색인을 처음부터 다시 만들어야 한다")
            hashes[int(tid)] = fingerprint
        return hashes

    def _prepare_threads(self, conn: sqlite3.Connection) -> _PreparedThreads:
        existing = self._thread_hashes(conn)
        inputs = _thread_inputs(conn)
        count = self.embedding.count_tokens
        previous = self._prepared_threads.fresh if self._prepared_threads is not None else {}
        fresh: dict[int, tuple[str, list[float]]] = {}
        pending: list[tuple[int, str, str]] = []
        count_batch = getattr(self.embedding, "count_tokens_batch", None)
        for batch in batched(inputs.items(), self.batch_size):
            if callable(count_batch):
                # 모델 호스트에서는 자르기 전 입력의 토큰 수를 묶어서 센다.
                count_batch(
                    [
                        thread_vector_text(title, summary, lines, lambda _text: 0)
                        for _, (title, summary, *lines) in batch
                    ]
                )
            for tid, (title, summary, *lines) in batch:
                text = thread_vector_text(title, summary, lines, count)
                fingerprint = thread_input_hash(text)
                if existing.get(tid) == fingerprint:
                    continue
                prepared = previous.get(tid)
                if prepared is not None and prepared[0] == fingerprint:
                    fresh[tid] = prepared
                else:
                    pending.append((tid, text, fingerprint))
        vectors = self._embed([text for _, text, _ in pending])
        fresh.update(
            (tid, (fingerprint, vector))
            for (tid, _, fingerprint), vector in zip(pending, vectors, strict=True)
        )
        return _PreparedThreads(inputs, existing, fresh)

    def _sync_threads(self, conn: sqlite3.Connection) -> None:
        prepared = self._prepared_threads
        if prepared is None:
            return
        if prepared.inputs != _thread_inputs(conn) or prepared.existing != self._thread_hashes(conn):
            # 읽기와 쓰기 사이에 카드가 바뀌면 새 상태를 읽고 트랜잭션 밖에서 다시 준비한다.
            raise NeedsPreparation(lambda _stop_requested: None)
        removed = prepared.existing.keys() - prepared.inputs.keys()
        conn.executemany("DELETE FROM thread_vec WHERE thread_id=?", ((tid,) for tid in removed))
        conn.executemany("DELETE FROM thread_index WHERE thread_id=?", ((tid,) for tid in removed))
        for tid, (fingerprint, vector) in prepared.fresh.items():
            conn.execute(
                "INSERT INTO thread_index(thread_id,input_hash,embed_model,indexed_at) VALUES (?,?,?,?)"
                " ON CONFLICT(thread_id) DO UPDATE SET input_hash=excluded.input_hash,"
                " embed_model=excluded.embed_model,indexed_at=excluded.indexed_at",
                (tid, fingerprint, self.embedding.model_name, now_utc()),
            )
            conn.execute("DELETE FROM thread_vec WHERE thread_id=?", (tid,))
            conn.execute(
                "INSERT INTO thread_vec(thread_id,embedding) VALUES (?,?)",
                (tid, sqlite_vec.serialize_float32(_checked_vector(vector))),
            )

    def run_batch(self, ctx: BatchContext, cursor: Any | None) -> BatchResult:
        self.pin_model(ctx.conn, self.embedding.model_name, self.embedding.dimension)
        if self._prepared_vectors is None:
            self.prepare_batch(ctx, cursor)
        if self._plan is None:
            raise RuntimeError("색인 실행 목록을 준비하지 못했습니다")
        selected, rest = self._plan[: self.batch_size], self._plan[self.batch_size :]
        keywords = self._prepared_keywords
        if not rest:
            if keywords is None or keywords.state != self._keyword_state(ctx.conn):
                # 읽기와 쓰기 사이에 키워드 표가 바뀌면 새 상태를 읽고 트랜잭션 밖에서 다시 준비한다.
                self._prepared_keywords = None
                raise NeedsPreparation(lambda _stop_requested: None)
            if keywords.fill:
                for mid, row in keywords.fill.items():
                    self._insert_keywords(ctx.conn, mid, row)
                self._prepared_keywords = None
                return BatchResult(None, 0, False, remaining=len(selected), closing=True)
            self._sync_threads(ctx.conn)
        writes: list[Source] = []
        for owner, source, old in selected:
            if source is not None and _unchanged(ctx.conn, source, old):
                ctx.conn.execute(
                    "UPDATE chunk_vec SET triage_state=? WHERE chunk_id IN"
                    " (SELECT id FROM index_chunk WHERE owner_kind=? AND owner_key=?)",
                    (source.state, *owner),
                )
                ctx.conn.execute(
                    "UPDATE index_source SET triage_state=? WHERE owner_kind=? AND owner_key=?",
                    (source.state, *owner),
                )
                if _has_raw_input_column(ctx.conn):
                    ctx.conn.execute(
                        "UPDATE index_source SET raw_input_hash=? WHERE owner_kind=? AND owner_key=?",
                        (source.raw_input_hash, *owner),
                    )
                continue
            self._delete(ctx.conn, owner)
            if source is not None:
                writes.append(source)
        self._write(ctx.conn, writes, self._prepared_vectors)
        self._prepared_vectors = None
        if not rest:
            if keywords is not None and keywords.rows is not None:
                self._compact_keywords(ctx.conn, keywords.rows)
            self._prepared_keywords = None
            self._sync_filenames(ctx.conn)
            self._sync_people(ctx.conn)
            ids = (
                ctx.params["mail_ids"]
                if "mail_ids" in ctx.params
                else [int(r[0]) for r in ctx.conn.execute("SELECT mail_id FROM mail_body")]
            )
            # 실행 목록을 만든 뒤 온 사건(제외 등)은 반영하지 않았으므로 완료로 넘기지 않는다.
            mark_done(ctx.conn, INDEX, ids, INDEX_TYPES, _raw_hash("pipeline"), revision_limit=self._revision)
        self._plan = rest
        # 입력 지문 비교로 만든 실행 계획을 재사용한다. 다시 전체를 조립하거나 세지 않는다.
        return BatchResult(None, len(selected), not rest, remaining=len(rest))

    def _scoped_changes(
        self, conn: sqlite3.Connection, ids: set[int]
    ) -> list[tuple[tuple[str, str], Source | None, sqlite3.Row | None]]:
        quotes_by_mail = quote_blocks(conn)
        ids = ids | self._changed_quote_mails(conn, ids, quotes_by_mail)
        if not ids:
            return []
        sources = self.sources(conn, ids, quotes_by_mail=quotes_by_mail)
        has_arc = _has_archive_view(conn)
        if has_arc:
            file_users_sql = (
                "SELECT mail_id FROM content_attachment WHERE blob_hash=? AND is_inline=0 UNION"
                " SELECT mail_id FROM content_body_image WHERE blob_hash=? UNION"
                " SELECT mail_id FROM content_archive_member WHERE member_hash=? AND status='ok'"
            )
        else:
            file_users_sql = (
                "SELECT mail_id FROM content_attachment WHERE blob_hash=? AND is_inline=0 UNION"
                " SELECT mail_id FROM content_body_image WHERE blob_hash=?"
            )
        for owner, file_source in list(sources.items()):
            if owner[0] != "mail" and file_source.state != "indexed":
                users = conn.execute(
                    file_users_sql,
                    (owner[1], owner[1], owner[1]) if has_arc else (owner[1], owner[1]),
                )
                if any(self.mail_state(conn, int(row[0])) == "indexed" for row in users):
                    sources[owner] = replace(file_source, state="indexed")
        owners = {("mail", str(mid)) for mid in ids}
        owners.update((kind, key) for mid in ids for kind, key, _ in _files(conn, mid))
        owners.update(
            ("image", row[0])
            for mid in ids
            for row in conn.execute("SELECT blob_hash FROM signature_image WHERE mail_id=?", (mid,))
        )
        groups: list[str] = []
        args: list[str] = []
        for kind in {owner[0] for owner in owners}:
            keys = [key for owner_kind, key in owners if owner_kind == kind]
            groups.append("(owner_kind=? AND owner_key IN (" + ",".join("?" for _ in keys) + "))")
            args.extend([kind, *keys])
        previous = {
            (r["owner_kind"], r["owner_key"]): r
            for r in conn.execute("SELECT * FROM index_source WHERE " + " OR ".join(groups), args)  # noqa: S608
        }
        changes: list[tuple[tuple[str, str], Source | None, sqlite3.Row | None]] = []
        skipped = self._skipped_hashes(conn)
        for owner in owners | set(sources):
            old, source = previous.get(owner), sources.get(owner)
            if old is not None and old["embed_model"] != self.embedding.model_name:
                raise ModelMismatch("기존 색인의 임베딩 모델이 다르다. 색인을 처음부터 다시 만들어야 한다")
            if source is None and owner[0] != "mail" and owner[1] not in skipped:
                users = conn.execute(
                    file_users_sql,
                    (owner[1], owner[1], owner[1]) if has_arc else (owner[1], owner[1]),
                )
                if any(self.mail_state(conn, int(r[0])) in ELIGIBLE for r in users):
                    continue
            if old is None and source is None:
                continue
            if (
                old is None
                or source is None
                or not _matches_index(conn, source, old["input_hash"])
                or old["triage_state"] != source.state
            ) or (_has_raw_input_column(conn) and old["raw_input_hash"] != source.raw_input_hash):
                changes.append((owner, source, old))
        return changes

    def _changed_quote_mails(
        self, conn: sqlite3.Connection, ids: set[int], quotes_by_mail: dict[int, list[QuoteBlock]]
    ) -> set[int]:
        """묶음 밖의 새 복원 메일과 인용 연결이 바뀐 실제 메일을 함께 처리한다."""
        raw_column = _has_raw_input_column(conn)
        hashes = "s.raw_input_hash" if raw_column else "NULL"
        existing = {
            int(key): raw_hash
            for key, raw_hash in conn.execute(
                f"SELECT s.owner_key,{hashes} FROM index_source s"  # noqa: S608 - 열 식 두 가지 중 하나
                " WHERE s.owner_kind='mail' AND s.owner_key IN ("
                " SELECT owner_key FROM index_chunk WHERE owner_kind='mail' AND part='quote'"
                " UNION SELECT CAST(id AS TEXT) FROM mail WHERE is_restored=1)"
            )
        }
        restored = {int(row[0]) for row in conn.execute("SELECT id FROM mail WHERE is_restored=1")}
        candidates = (existing.keys() | quotes_by_mail.keys() | restored) - ids
        if not candidates:
            return set()
        names = _file_names(conn)
        skipped = self._skipped_hashes(conn)
        changed = set()
        for mid in candidates:
            state = self.mail_state(conn, mid)
            if state not in ELIGIBLE:
                if mid in existing:
                    changed.add(mid)
                continue
            raw = _mail_raw_hash(conn, mid, names, tuple(quotes_by_mail.get(mid, ())), skipped=skipped)
            if raw is None or existing.get(mid) != raw[0]:
                changed.add(mid)
        return changed

    def _changes(
        self, conn: sqlite3.Connection
    ) -> list[tuple[tuple[str, str], Source | None, sqlite3.Row | None]]:
        previous = {(r["owner_kind"], r["owner_key"]): r for r in conn.execute("SELECT * FROM index_source")}
        changes: list[tuple[tuple[str, str], Source | None, sqlite3.Row | None]] = []
        if any(row["embed_model"] != self.embedding.model_name for row in previous.values()):
            raise ModelMismatch("기존 색인의 임베딩 모델이 다르다. 색인을 처음부터 다시 만들어야 한다")
        raw_column = _has_raw_input_column(conn)
        if previous and raw_column:
            snapshot = self._raw_snapshot(conn)
            if snapshot is not None:
                changed_mail = {
                    int(key)
                    for (kind, key), (raw_hash, state) in snapshot.items()
                    if kind == "mail"
                    and (
                        (old := previous.get((kind, key))) is None
                        or old["raw_input_hash"] != raw_hash
                        or old["triage_state"] != state
                        or len(old["input_hash"]) != 64
                    )
                }
                changed_owners = {
                    owner
                    for owner, (raw_hash, state) in snapshot.items()
                    if (old := previous.get(owner)) is None
                    or old["raw_input_hash"] != raw_hash
                    or old["triage_state"] != state
                    or len(old["input_hash"]) != 64
                }
                changed_owners.update(owner for owner in previous if owner not in snapshot)
                if not changed_owners:
                    return []
                changed_files = {owner for owner in changed_owners if owner[0] != "mail"}
                sources = self.sources(conn, changed_mail, changed_files)
                for owner in changed_owners:
                    old = previous.get(owner)
                    candidate = sources.get(owner)
                    if owner in snapshot:
                        if candidate is None:
                            raise RuntimeError(f"변경 원천을 만들지 못했다: {owner}")
                        _raw_hash_value, state = snapshot[owner]
                        if candidate.state != state:
                            candidate = replace(candidate, state=state)
                        changes.append((owner, candidate, old))
                    else:
                        changes.append((owner, None, old))
                return changes
        sources = self.sources(conn)
        for owner, candidate in sources.items():
            old = previous.get(owner)
            if (
                old is None
                or not _matches_index(conn, candidate, old["input_hash"])
                or old["triage_state"] != candidate.state
            ):
                changes.append((owner, candidate, old))
            elif (
                old is not None
                and "raw_input_hash" in old
                and old["raw_input_hash"] != candidate.raw_input_hash
            ):
                # 이전 색인의 원문 요약값을 임베딩 없이 채운다.
                changes.append((owner, candidate, old))
        changes.extend((owner, None, old) for owner, old in previous.items() if owner not in sources)
        return changes

    def _raw_snapshot(self, conn: sqlite3.Connection) -> dict[tuple[str, str], tuple[str, str]] | None:
        names = _file_names(conn)
        skipped = self._skipped_hashes(conn)
        quotes_by_mail = quote_blocks(conn)
        result: dict[tuple[str, str], tuple[str, str]] = {}
        file_states: dict[tuple[str, str], tuple[str, str]] = {}
        for row in conn.execute("SELECT mail_id FROM mail_body ORDER BY mail_id"):
            mid = int(row[0])
            state = self.mail_state(conn, mid)
            if state not in ELIGIBLE:
                continue
            key = str(mid)
            raw_input = _mail_raw_hash(conn, mid, names, tuple(quotes_by_mail.get(mid, ())), skipped=skipped)
            if raw_input is None:
                return None
            result[("mail", key)] = (raw_input[0], str(state))
            for raw_file in raw_input[1]:
                kind, file_key, _name, description, content, _part = raw_file
                owner = (kind, file_key)
                digest = _raw_hash("file", *raw_file)
                qualifies = (kind == "image" and bool(description)) or (
                    kind == "attachment" and bool(content.strip())
                )
                if not qualifies:
                    continue
                previous_state = file_states.get(owner)
                effective = (
                    "indexed"
                    if state == "indexed" or (previous_state and previous_state[1] == "indexed")
                    else str(state)
                )
                file_states[owner] = (digest, effective)
        result.update(file_states)
        return result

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

    def _keyword_row(self, keywords: tuple[str, str, str], grams: str, file_grams: str) -> KeywordRow:
        return self.tokenize(keywords[0]), self.tokenize(keywords[1]), keywords[2], grams, file_grams

    def _write_keywords(
        self, conn: sqlite3.Connection, mid: int, keywords: tuple[str, str, str], grams: str, file_grams: str
    ) -> None:
        self._insert_keywords(conn, mid, self._keyword_row(keywords, grams, file_grams))

    @staticmethod
    def _insert_keywords(conn: sqlite3.Connection, mid: int, row: KeywordRow) -> None:
        doc = conn.execute("INSERT INTO fts_doc(mail_id,live) VALUES (?,1)", (mid,))
        conn.execute(
            "INSERT INTO mail_fts(rowid, subject, body, attachments, grams, file_grams) VALUES (?,?,?,?,?,?)",
            (doc.lastrowid, *row),
        )

    @staticmethod
    def _keyword_state(conn: sqlite3.Connection) -> _KeywordState | None:
        if not _has_file_grams(conn):
            return None
        return _KeywordState(
            {int(r[0]): int(r[1]) for r in conn.execute("SELECT mail_id,docid FROM fts_doc WHERE live=1")},
            int(conn.execute("SELECT COUNT(*) FROM fts_doc WHERE live=0").fetchone()[0]),
            conn.execute("SELECT 1 FROM search_keyword_rebuild").fetchone() is not None,
        )

    def _prepare_keywords(
        self, conn: sqlite3.Connection, batch: list[tuple[tuple[str, str], Source | None, sqlite3.Row | None]]
    ) -> _PreparedKeywords:
        """마지막 묶음을 쓴 뒤의 키워드 표를 트랜잭션 밖에서 만든다. 다시 채울 때만 전체를 읽는다.

        이미 색인된 메일은 색인에 든 토큰을 그대로 옮긴다. 원천을 다시 분석하면 메일 수에 비례해 수십 초가
        걸린다. 다시 만들기 예약이 있고 키워드 행이 없는 메일(칸·조각 규칙을 바꾼 마이그레이션 뒤)만 원천에서
        만든다. 그 메일은 키워드 검색에 없던 것이라 묶음마다 바로 저장하고, 멈추면 남은 메일부터 이어 한다.
        """
        state = self._keyword_state(conn)
        if state is None:
            return _PreparedKeywords(None)
        changed = {
            int(key): source
            for (kind, key), source, old in batch
            if kind == "mail" and not _unchanged(conn, source, old)
        }
        if state.rebuild:
            missing = [
                int(r[0])
                for r in conn.execute(
                    "SELECT b.mail_id FROM index_source i"
                    " JOIN mail_body b ON b.mail_id=CAST(i.owner_key AS INTEGER)"
                    " WHERE i.owner_kind='mail' ORDER BY b.mail_id"
                )
                if int(r[0]) not in state.live and int(r[0]) not in changed
            ]
            if missing:
                return _PreparedKeywords(state, fill=self._source_keywords(conn, missing[:KEYWORD_FILL]))
        kept = state.live.keys() - changed.keys()
        written = {mid: source for mid, source in changed.items() if source is not None}
        dead = state.dead + len(state.live) - len(kept)
        if not state.rebuild and dead * 5 <= len(kept) + len(written):
            return _PreparedKeywords(state)
        rows = self._indexed_keywords(conn, kept)
        for mid, source in written.items():
            if source.keywords is not None:
                rows[mid] = self._keyword_row(source.keywords, source.grams, source.file_grams)
        return _PreparedKeywords(state, rows=dict(sorted(rows.items())))

    def _source_keywords(self, conn: sqlite3.Connection, mids: list[int]) -> dict[int, KeywordRow]:
        names = _file_names(conn)
        skipped = self._skipped_hashes(conn)
        quotes_by_mail = quote_blocks(conn)
        self._prime_source_inputs(conn, mids, quotes_by_mail)
        rows: dict[int, KeywordRow] = {}
        for mid in mids:
            source, _ = _mail_source(
                conn,
                mid,
                "",
                self.embedding.count_tokens,
                self._keyword_files,
                names,
                tuple(quotes_by_mail.get(mid, ())),
                skipped=skipped,
            )
            if source is not None and source.keywords is not None:
                rows[mid] = self._keyword_row(source.keywords, source.grams, source.file_grams)
        return rows

    @staticmethod
    def _indexed_keywords(conn: sqlite3.Connection, mids: Collection[int]) -> dict[int, KeywordRow]:
        """색인에 든 토큰을 메일·칸마다 위치 순서로 이어 붙인다. 다시 넣으면 같은 토큰·위치가 된다."""
        columns: dict[int, dict[str, str]] = {mid: {} for mid in mids}
        # 내용 없는(contentless) FTS라 원래 글은 없고 역색인만 있다. temp라 읽기 전용 연결에서도 만든다.
        conn.execute(
            "CREATE VIRTUAL TABLE IF NOT EXISTS temp.mail_fts_token USING fts5vocab(main,mail_fts,instance)"
        )
        tokens = conn.execute(
            "SELECT d.mail_id,t.col,t.term FROM temp.mail_fts_token t JOIN fts_doc d ON d.docid=t.doc"
            " WHERE d.live=1 ORDER BY t.doc,t.col,t.offset"
        )
        for (mid, column), group in groupby(tokens, key=lambda r: (int(r[0]), str(r[1]))):
            if mid in columns:
                columns[mid][column] = " ".join(r[2] for r in group)
        return {mid: tuple(text.get(c, "") for c in KEYWORD_COLUMNS) for mid, text in columns.items()}

    def _compact_keywords(self, conn: sqlite3.Connection, rows: dict[int, KeywordRow]) -> None:
        """준비한 행으로 키워드 표를 한 트랜잭션에서 바꾼다. 다른 연결은 옛 표나 새 표만 본다."""
        conn.execute("INSERT INTO mail_fts(mail_fts) VALUES ('delete-all')")
        conn.execute("DELETE FROM fts_doc")
        for mid, row in rows.items():
            self._insert_keywords(conn, mid, row)
        conn.execute("DELETE FROM search_keyword_rebuild")

    def _write(
        self, conn: sqlite3.Connection, sources: list[Source], prepared: list[list[float]] | None = None
    ) -> None:
        texts = [t for source in sources for t in source.texts]
        vectors = iter(
            prepared if prepared is not None else self.embedding.encode_documents(texts) if texts else []
        )
        for source in sources:
            self._write_one(conn, source, vectors)

    def _write_one(self, conn: sqlite3.Connection, source: Source, vectors: Iterator[list[float]]) -> None:
        if _has_raw_input_column(conn):
            conn.execute(
                "INSERT INTO index_source"
                " (owner_kind,owner_key,input_hash,triage_state,embed_model,indexed_at,raw_input_hash)"
                " VALUES (?,?,?,?,?,?,?)",
                (
                    source.kind,
                    source.key,
                    source.fingerprint,
                    source.state,
                    self.embedding.model_name,
                    now_utc(),
                    source.raw_input_hash,
                ),
            )
        else:
            conn.execute(
                "INSERT INTO index_source"
                " (owner_kind,owner_key,input_hash,triage_state,embed_model,indexed_at)"
                " VALUES (?,?,?,?,?,?)",
                (
                    source.kind,
                    source.key,
                    source.fingerprint,
                    source.state,
                    self.embedding.model_name,
                    now_utc(),
                ),
            )
        for seq, piece in enumerate(source.chunks):
            vector = _checked_vector(next(vectors))
            chunk = conn.execute(
                "INSERT INTO index_chunk(owner_kind,owner_key,seq,part,start,end,token_count,embed_model)"
                " VALUES (?,?,?,?,?,?,?,?)",
                (
                    source.kind,
                    source.key,
                    seq,
                    piece.part,
                    piece.start,
                    piece.end,
                    self.embedding.count_tokens(piece.text),
                    self.embedding.model_name,
                ),
            )
            conn.execute(
                "INSERT INTO chunk_vec(chunk_id, embedding, owner_kind, triage_state) VALUES (?,?,?,?)",
                (chunk.lastrowid, sqlite_vec.serialize_float32(vector), source.kind, source.state),
            )
        if source.keywords is not None:
            self._write_keywords(conn, int(source.key), source.keywords, source.grams, source.file_grams)
