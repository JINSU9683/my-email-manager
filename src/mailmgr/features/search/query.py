"""메일 단위 하이브리드 검색. 색인과 정본 표를 읽기만 한다."""

from __future__ import annotations

import json
import math
import sqlite3
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from concurrent.futures import Future, TimeoutError
from contextlib import suppress
from datetime import date
from functools import cached_property
from threading import Thread
from time import perf_counter
from typing import Any

import sqlite_vec  # type: ignore[import-untyped]

from mailmgr.core.embedding import Embedding, EmbeddingNotReady
from mailmgr.core.embedding.readiness import query_readiness_budget
from mailmgr.core.file_skip import EMPTY_SKIP, SkipRule
from mailmgr.core.jobs import GpuLease
from mailmgr.core.llm import RateLimited
from mailmgr.core.store.quote_links import (
    ELIGIBLE_MAIL_STATE,
    MAIL_STAMP,
    representative_carriers,
    with_carrier_matches,
)
from mailmgr.features.search.adapters.kiwi import Tokenizer, default_tokenizer
from mailmgr.features.search.adapters.reranker import Reranker, RerankerUnavailable
from mailmgr.features.search.domain.filenames import filename_key
from mailmgr.features.search.domain.query import (
    MAX_QUERY_LENGTH,
    TUNING,
    Filters,
    Rewrite,
    SearchTuning,
    fold_threads,
    parse_filters,
    parse_rewrite,
    preview,
    rrf,
)
from mailmgr.features.search.domain.rules import (
    attachment_prefix,
    clean_text,
    identifier_tokens,
    preservation_identifiers,
    source_text,
    without_signature,
)
from mailmgr.features.search.filenames import (
    filename_index_ready,
    keyword_filenames,
    nearest_filenames,
)
from mailmgr.features.search.quotes import quote_blocks, quote_text
from mailmgr.features.search.service import (
    ChunkTextCache,
    StaleChunk,
    _file_raw_input,
    _files,
    _has_thread_index,
    _keyword_body,
    chunk_text,
)

RewriteCall = Callable[[str, date], str]


def _bounded(
    call: Callable[[], str], seconds: float, check_cancel: Callable[[], None], clock: Callable[[], float]
) -> str:
    # 호출자는 자기 연결을 연다. 요청 연결을 시간 초과 뒤의 스레드에 넘기지 않는다.
    future: Future[str] = Future()

    def run() -> None:
        try:
            future.set_result(call())
        except Exception as exc:
            future.set_exception(exc)

    Thread(target=run, name="mailmgr-query-rewrite", daemon=True).start()
    deadline = clock() + seconds
    while True:
        check_cancel()
        remaining = deadline - clock()
        if remaining <= 0:
            raise TimeoutError()
        try:
            return future.result(timeout=min(0.05, remaining))
        except TimeoutError:
            if future.done():
                raise


_VECTOR_BASE = (
    "SELECT c.id,c.owner_kind,c.owner_key,v.distance FROM chunk_vec v JOIN index_chunk c ON c.id=v.chunk_id"
    " WHERE v.embedding MATCH ? AND k=?"
)
_MAIL_CHUNKS = (
    # json_each에 조각마다 다시 들어가지 않도록 적격 번호로 소유자 인덱스를 조회한다.
    "SELECT c.id FROM eligible_mail e CROSS JOIN index_chunk c"
    " ON c.owner_kind='mail' AND c.owner_key=CAST(e.id AS TEXT)"
)
_SHARED_CHUNKS = (
    "SELECT c.id FROM ("
    " SELECT a.blob_hash FROM eligible_mail e JOIN content_attachment a ON a.mail_id=e.id"
    " WHERE a.blob_hash IS NOT NULL UNION"
    " SELECT b.blob_hash FROM eligible_mail e JOIN content_body_image b ON b.mail_id=e.id UNION"
    " SELECT m.member_hash AS blob_hash FROM eligible_mail e JOIN content_archive_member m ON m.mail_id=e.id"
    " WHERE m.status='ok' AND m.member_hash IS NOT NULL"
    ") f JOIN index_chunk c ON c.owner_key=f.blob_hash AND c.owner_kind IN ('attachment','image')"
)
_ELIGIBLE_IDS = "SELECT value AS id FROM json_each(?)"
_ATTACHMENT_NAMES = (
    "SELECT mail_id,filename FROM content_attachment WHERE is_inline=0 AND filename IS NOT NULL"
)
_VEC_MAX_K = 4096
_KEYWORD_RANK = (
    "SELECT d.mail_id,d.docid,bm25(mail_fts,?,?,?,?,?) AS score FROM mail_fts"
    " JOIN fts_doc d ON d.docid=mail_fts.rowid WHERE mail_fts MATCH ? AND d.live=1"
)
WORD_COLUMNS = {True: "{subject body attachments}", False: "{subject body}"}
GRAM_COLUMNS = {True: ("grams", "file_grams"), False: ("grams",)}
THREAD_CANDIDATES = 5
_THREAD_MEMBERS = (
    " FROM thread_card c JOIN thread_index i ON i.thread_id=c.thread_id AND i.embed_model=?"
    " JOIN thread_member tm ON tm.thread_id=c.thread_id JOIN mail_status s ON s.mail_id=tm.mail_id"
    " WHERE c.status='done' AND c.method='llm' AND s.state IN ('indexed','record_only')"
)
_THREAD_VECTOR_SQL = (
    "SELECT v.thread_id,v.distance FROM thread_vec v WHERE v.embedding MATCH ? AND k=?"  # noqa: S608
    " AND v.thread_id IN (SELECT c.thread_id"
    + _THREAD_MEMBERS
    + " AND (? IS NULL OR c.thread_id IN (SELECT value FROM json_each(?)))) ORDER BY v.distance"
)


def nearest_thread_ids(
    conn: sqlite3.Connection, thread_id: int, *, exclude: Sequence[int], limit: int
) -> tuple[int, ...]:
    """이미 색인된 카드 벡터로 같은 모델의 이웃을 찾는다."""
    if limit <= 0 or not _has_thread_index(conn):
        return ()
    seed = conn.execute(
        "SELECT i.embed_model,v.embedding FROM thread_index i JOIN thread_vec v USING(thread_id)"
        " JOIN thread_card c ON c.thread_id=i.thread_id"
        " WHERE i.thread_id=? AND c.status='done' AND c.method='llm'",
        (thread_id,),
    ).fetchone()
    if seed is None:
        return ()
    rows = conn.execute(
        "SELECT v.thread_id,v.distance FROM thread_vec v WHERE v.embedding MATCH ? AND k=?"  # noqa: S608
        " AND v.thread_id IN (SELECT c.thread_id"
        + _THREAD_MEMBERS
        + " AND c.thread_id NOT IN (SELECT value FROM json_each(?))) ORDER BY v.distance",
        (seed[1], limit, seed[0], json.dumps([thread_id, *exclude])),
    )
    return tuple(tid for tid, _ in sorted(rows, key=lambda row: (row[1], row[0])))


def _word_expression(columns: str, words: Iterable[str]) -> str:
    return " OR ".join(columns + ' : "' + word.replace('"', '""') + '"' for word in words)


def _probe_limit(limit: int) -> int:
    # vec0의 k 상한이나 호출자가 지정한 0개 요청을 예비 조회가 바꾸지 않는다.
    if 0 < limit < _VEC_MAX_K:
        return min(_VEC_MAX_K, limit + max(4, limit // 8))
    return limit


def keyword_expression(tokenizer: Tokenizer, query: str, *, attachments: bool = True) -> str:
    """attachments=False면 제목·본문 칸과 제목·본문 조각만 찾는다."""
    words = dict.fromkeys(tokenizer(query).split())
    literals = _word_expression(WORD_COLUMNS[attachments], words)
    expressions = tokenizer.gram_phrases(query, GRAM_COLUMNS[attachments])
    return " OR ".join([literals, *expressions] if literals else expressions)


class SearchService:
    def __init__(
        self,
        embedding: Embedding,
        *,
        rewrite_call: RewriteCall | None = None,
        reranker: Reranker | None = None,
        lease: GpuLease | None = None,
        tokenizer: Tokenizer | None = None,
        tuning: SearchTuning = TUNING,
        today: Callable[[], date] = date.today,
        rewrite_clock: Callable[[], float] = perf_counter,
        cutoff: Callable[[], str | None] = lambda: None,
        skip: Callable[[], SkipRule] = lambda: EMPTY_SKIP,
    ) -> None:
        self.embedding, self.rewrite_call, self.reranker = embedding, rewrite_call, reranker
        # 가져오기 시작일 경계(UTC). 검색마다 읽어 그보다 이른 메일을 늘 뺀다(검색 설계 "② 필터").
        self.cutoff = cutoff
        self.skip = skip
        self.lease = lease or GpuLease({"reranker": reranker.unload if reranker else lambda: None})
        self.tokenizer, self.tuning, self.today = tokenizer or default_tokenizer(), tuning, today
        self._rewrite_clock = rewrite_clock

    def search(
        self,
        conn: sqlite3.Connection,
        question: str,
        *,
        filters: Mapping[str, object] | None = None,
        mail_ids: Collection[int] | None = None,
        previous_rewrite: Mapping[str, object] | None = None,
        page: int = 1,
        mode: str = "hybrid",
        rewrite: bool = True,
        rerank: bool = True,
        attachments: bool = True,
        evidence_chunks: int = 1,
        ready_wait: float = 2.0,
        check_cancel: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        with query_readiness_budget(ready_wait):
            return self._search(
                conn,
                question,
                filters=filters,
                mail_ids=mail_ids,
                previous_rewrite=previous_rewrite,
                page=page,
                mode=mode,
                rewrite=rewrite,
                rerank=rerank,
                attachments=attachments,
                evidence_chunks=evidence_chunks,
                check_cancel=check_cancel,
            )

    def _search(
        self,
        conn: sqlite3.Connection,
        question: str,
        *,
        filters: Mapping[str, object] | None,
        mail_ids: Collection[int] | None,
        previous_rewrite: Mapping[str, object] | None,
        page: int,
        mode: str,
        rewrite: bool,
        rerank: bool,
        attachments: bool,
        evidence_chunks: int,
        check_cancel: Callable[[], None] | None,
    ) -> dict[str, Any]:
        check = check_cancel or (lambda: None)
        check()
        question = question.strip()
        if (
            not question
            or len(question) > MAX_QUERY_LENGTH
            or page < 1
            or mode not in {"keyword", "vector", "hybrid"}
        ):
            raise ValueError("검색 입력을 확인하세요")
        started = perf_counter()
        timings = dict.fromkeys(
            ("rewrite", "keyword", "vector", "fusion", "expansion", "reranker", "presentation"), 0.0
        )
        skipped: dict[str, str] = {}
        transformed = Rewrite(question)
        tick = perf_counter()
        if previous_rewrite is not None:
            transformed = parse_rewrite(previous_rewrite, question)
        elif rewrite and self.rewrite_call is not None:
            try:
                today = self.today()
                raw = _bounded(
                    lambda: self.rewrite_call(question, today),  # type: ignore[misc]
                    self.tuning.rewrite_timeout,
                    check,
                    self._rewrite_clock,
                )
                transformed = parse_rewrite(raw, question, today=today)
                if transformed == Rewrite(question):
                    skipped["rewrite"] = "질의 변환 생략: 유효한 변환 없음"
            except InterruptedError:
                raise
            except RateLimited:
                skipped["rewrite"] = "질의 변환 생략: 요청 한도"
            except TimeoutError:
                skipped["rewrite"] = "질의 변환 생략: 시간 초과"
            except Exception:
                skipped["rewrite"] = "질의 변환 생략: 호출 실패"
        elif rewrite:
            skipped["rewrite"] = "질의 변환 생략: 모델 없음"
        timings["rewrite"] = perf_counter() - tick
        check()
        effective = parse_filters(filters) if filters is not None else transformed.filters
        resolved = self._resolve_people(conn, effective)
        request = _Request(self, conn, effective, resolved, attachments=attachments, mail_ids=mail_ids)
        lists: list[tuple[list[int], float]] = []
        keyword_lists: list[tuple[list[int], float]] = []
        semantic_unavailable = False
        keyword_ranks: dict[int, int] = {}
        semantic_ranks: dict[int, int] = {}
        # 첨부 이름 목록은 "첨부 안에서도 찾기"를 켰고 계수가 0보다 클 때만 더한다.
        factor = self.tuning.filename_factor if attachments else 0.0
        for index, query in enumerate((transformed.query, *transformed.variants)):
            weight = 1.0 if index == 0 else self.tuning.variant_weight
            if mode != "vector":
                tick = perf_counter()
                matches = request.keyword(query)
                lists.append((matches, weight * self.tuning.keyword_weight))
                keyword_lists.append(lists[-1])
                for rank, mid in enumerate(matches, 1):
                    keyword_ranks[mid] = min(keyword_ranks.get(mid, rank), rank)
                if factor > 0:
                    lists.append(
                        (request.filename_keyword(query), weight * self.tuning.keyword_weight * factor)
                    )
                    keyword_lists.append(lists[-1])
                timings["keyword"] += perf_counter() - tick
                check()
            if mode != "keyword" and not semantic_unavailable:
                tick = perf_counter()
                named: list[int] = []
                try:
                    matches = request.vector(query)
                    if factor > 0:
                        named = request.filename_vector(query)
                except EmbeddingNotReady:
                    semantic_unavailable = True
                    skipped["vector"] = "의미 검색 준비 중이라 키워드 결과만 보였습니다"
                    matches = []
                lists.append((matches, weight * self.tuning.vector_weight))
                if factor > 0:
                    lists.append((named, weight * self.tuning.vector_weight * factor))
                for rank, mid in enumerate(matches, 1):
                    semantic_ranks[mid] = min(semantic_ranks.get(mid, rank), rank)
                timings["vector"] += perf_counter() - tick
                check()
        if semantic_unavailable:
            # 변형 질의 중 준비 상태가 바뀌어도 이 응답 전체는 키워드 결과로 일관되게 낸다.
            semantic_ranks.clear()
            request.chunks.clear()
            request.similar_names.clear()
            lists = keyword_lists
            if mode == "vector":
                tick = perf_counter()
                for index, query in enumerate((transformed.query, *transformed.variants)):
                    check()
                    weight = 1.0 if index == 0 else self.tuning.variant_weight
                    matches = request.keyword(query)
                    lists.append((matches, weight * self.tuning.keyword_weight))
                    for rank, mid in enumerate(matches, 1):
                        keyword_ranks[mid] = min(keyword_ranks.get(mid, rank), rank)
                    if factor > 0:
                        lists.append(
                            (request.filename_keyword(query), weight * self.tuning.keyword_weight * factor)
                        )
                timings["keyword"] += perf_counter() - tick
        thread_candidates: list[dict[str, int | float]] = []
        if mode != "keyword" and not semantic_unavailable:
            tick = perf_counter()
            # 메일 조각이 없어 질의 벡터를 처음 요청한 경우에도 기존 메일 결과는 유지한다.
            with suppress(EmbeddingNotReady):
                thread_candidates = request.thread_candidates(transformed.query, check)
            timings["vector"] += perf_counter() - tick
            check()
        tick = perf_counter()
        fused = rrf(lists, self.tuning)[: self.tuning.result_limit]
        scores = dict(fused)
        ranking = [mid for mid, _ in fused]
        timings["fusion"] = perf_counter() - tick
        tick = perf_counter()
        extra = request.expand(ranking, transformed.query) if mode == "hybrid" else []
        timings["expansion"] = perf_counter() - tick
        check()
        unranked = [*ranking, *extra][: self.tuning.result_limit]
        tick = perf_counter()
        if rerank and self.reranker is not None and unranked:
            # RRF 시드를 우선하고 남은 후보 예산에 확장 메일을 넣는다.
            selected = list(dict.fromkeys([*ranking[: self.tuning.expansion_seeds], *extra, *ranking]))[
                : self.tuning.rerank_limit
            ]
            with self.lease.search_use() as available:
                if not available:
                    skipped["reranker"] = "야간 작업 중이라 리랭커 생략"
                else:
                    try:
                        documents = [request.document(mid, transformed.query) for mid in selected]
                        values = self.reranker.score(transformed.query, documents)
                        if len(values) != len(selected) or not all(math.isfinite(v) for v in values):
                            raise ValueError("리랭커 점수 오류")
                        head = sorted(zip(selected, values, strict=True), key=lambda item: -item[1])
                        scores.update(head)
                        unranked = [mid for mid, _ in head] + [mid for mid in unranked if mid not in selected]
                    except RerankerUnavailable as exc:
                        skipped["reranker"] = f"리랭커 생략: {exc}"
                    except Exception:
                        skipped["reranker"] = "리랭커 생략: 실행 실패"
        elif rerank and self.reranker is not None:
            # 리랭커를 꺼 둔 것(None)은 생략이 아니므로 표시하지 않는다.
            skipped["reranker"] = "리랭커 생략: 후보 없음"
        timings["reranker"] = perf_counter() - tick
        check()
        tick = perf_counter()
        exact_ranks: dict[int, int] = {}
        limit = min(self.tuning.exact_identifier_limit, self.tuning.result_limit)
        if limit > 0 and (mode != "vector" or semantic_unavailable):
            identifiers = preservation_identifiers(
                " ".join((question, transformed.query, *transformed.variants))
            )
            if identifiers:
                exact = request.exact_identifiers(identifiers, limit, check)
                if exact:
                    exact_ranks = {mid: rank for rank, mid in enumerate(exact, 1)}
                    remainder = [mid for mid in unranked if mid not in exact_ranks]
                    unranked = [*exact, *remainder][: self.tuning.result_limit]
        # 쪽 밖의 메일은 정렬·접기에 필요한 머리글만 읽는다.
        folded = fold_threads(
            [
                {"mail_id": mid, "thread_id": row["thread_id"]}
                for mid in unranked
                if (row := request.row(mid)) is not None
            ]
        )
        offset = (page - 1) * self.tuning.page_size
        query_vector = (
            request.query_vectors.get(transformed.query)
            if evidence_chunks > 1 and not semantic_unavailable
            else None
        )
        vector = sqlite_vec.serialize_float32(query_vector) if query_vector is not None else None
        page_items = []
        for group in folded[offset : offset + self.tuning.page_size]:
            mid = int(str(group["mail_id"]))

            def present(mid: int) -> dict[str, Any]:
                hit = request.item(mid, scores.get(mid, 0.0), transformed.query)
                hit["keyword_rank"] = keyword_ranks.get(mid)
                hit["semantic_rank"] = semantic_ranks.get(mid)
                if mid in exact_ranks:
                    hit["exact_identifier_rank"] = exact_ranks[mid]
                if evidence_chunks > 1:
                    hit["other_chunks"] = request.other_chunks(mid, vector, evidence_chunks - 1, check)
                return hit

            item = present(mid)
            children = group["thread_matches"]
            item["thread_matches"] = (
                [present(int(child["mail_id"])) for child in children] if isinstance(children, list) else []
            )
            item["more_in_thread"] = group["more_in_thread"]
            page_items.append(item)
        check()
        timings["presentation"] = perf_counter() - tick
        timings["total"] = perf_counter() - started
        return {
            "items": page_items,
            "page": page,
            "has_more": offset + self.tuning.page_size < len(folded),
            "total": len(folded),
            "mail_ids": unranked,
            "threads": thread_candidates,
            "rewrite": transformed.payload(),
            "filters": effective.payload(),
            "people": resolved,
            "skipped": skipped,
            "timings": timings,
        }

    @staticmethod
    def _resolve_people(conn: sqlite3.Connection, filters: Filters) -> list[dict[str, Any]]:
        result = []
        for person in filters.people:
            rows = conn.execute(
                "SELECT sender_address AS address FROM mail WHERE sender_address IS NOT NULL"
                " AND (instr(lower(COALESCE(sender_name,'')),lower(?))>0"
                " OR instr(lower(sender_address),lower(?))>0)"
                " UNION SELECT address FROM recipient WHERE address IS NOT NULL"
                " AND (instr(lower(COALESCE(name,'')),lower(?))>0 OR instr(lower(address),lower(?))>0)",
                (person, person, person, person),
            )
            addresses = sorted({r[0].casefold() for r in rows if r[0]})
            result.append({"text": person, "addresses": addresses, "found": bool(addresses)})
        return result


class _Request:
    def __init__(
        self,
        service: SearchService,
        conn: sqlite3.Connection,
        filters: Filters,
        people: list[dict[str, Any]],
        *,
        attachments: bool = True,
        mail_ids: Collection[int] | None = None,
    ) -> None:
        self.s, self.conn, self.filters, self.attachments = service, conn, filters, attachments
        self.cutoff = service.cutoff()
        self.skipped = service.skip().skipped_hashes(conn)
        self.addresses = {a for p in people for a in p["addresses"]}
        self.mail_ids = mail_ids
        self.prefilter = (
            bool(filters.from_date or filters.to_date or self.addresses)
            or self.cutoff is not None
            or mail_ids is not None
        )
        self._allowed: dict[int, bool] = {}
        self.rows: dict[int, sqlite3.Row | None] = {}
        self.chunks: dict[int, tuple[int, int]] = {}  # mail → (best rank, chunk id)
        self.fields: dict[int, list[str]] = {}
        self.texts: dict[int, str] = {}
        self.locations: dict[int, dict[str, Any] | None] = {}
        self.chunk_texts: dict[int, str] = {}
        self.source_cache = ChunkTextCache()
        self.query_vectors: dict[str, list[float]] = {}
        # 메일 → 이름으로 맞은 첨부 이름(키워드, 이름 벡터). 결과 줄의 "맞은 첨부 이름"에 더한다.
        self.keyword_names: dict[int, list[str]] = {}
        self.similar_names: dict[int, list[str]] = {}
        self._name_owners: dict[bool, dict[str, list[tuple[int, str]]]] = {}

    def encode(self, query: str) -> list[float]:
        """조각·첨부 이름·스레드 찾기는 질의 벡터를 함께 쓴다."""
        if query not in self.query_vectors:
            self.query_vectors[query] = self.s.embedding.encode_query(query)
        return self.query_vectors[query]

    def _filename_mails(self, keys: list[str], hits: dict[int, list[str]]) -> list[int]:
        """이름 순위를 그 이름의 첨부를 가진 메일 순위로 바꾼다(메일마다 가장 좋은 이름 순위)."""
        if not keys:
            return []
        owners = self._filename_owners(scoped=True in self._name_owners)
        best: dict[int, int] = {}
        for rank, key in enumerate(keys):
            for mid, filename in owners.get(key, []):
                if not self.allowed(mid):
                    continue
                best.setdefault(mid, rank)
                names = hits.setdefault(mid, [])
                if filename not in names:
                    names.append(filename)
        return sorted(best, key=lambda mid: (best[mid], mid))[: self.s.tuning.candidates]

    def _filename_owners(self, *, scoped: bool) -> dict[str, list[tuple[int, str]]]:
        if scoped not in self._name_owners:
            scope = " AND mail_id IN (" + _ELIGIBLE_IDS + ")" if scoped else ""
            params = self._eligible_params if scoped else ()
            owners: dict[str, list[tuple[int, str]]] = {}
            for mid, name in self.conn.execute(
                _ATTACHMENT_NAMES + scope + " ORDER BY mail_id,ordinal", params
            ):
                key = filename_key(name)
                if key:
                    owners.setdefault(key, []).append((mid, name))
            if self.conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='view' AND name='content_archive_member'"
            ).fetchone():
                arc_where = " WHERE mail_id IN (" + _ELIGIBLE_IDS + ")" if scoped else ""
                for mid, path, display_path in self.conn.execute(
                    "SELECT mail_id, path, display_path FROM content_archive_member"  # noqa: S608
                    + arc_where
                    + " ORDER BY mail_id, attachment_id, ordinal",
                    params,
                ):
                    leaf = str(path or "").rsplit("/", 1)[-1]
                    key = filename_key(leaf)
                    if key:
                        owners.setdefault(key, []).append((int(mid), str(display_path)))
            self._name_owners[scoped] = owners
        return self._name_owners[scoped]

    def _filename_keys(self, find: Callable[[int, Collection[str] | None], list[str]]) -> list[str]:
        limit = self.s.tuning.filename_candidates
        if not self.prefilter or limit <= 0:
            return find(limit, None)
        if self._broad_filter:
            probe = _probe_limit(limit)
            keys = find(probe, None)
            if not keys:
                return []
            owners = self._filename_owners(scoped=False)
            eligible = [key for key in keys if any(self.allowed(mid) for mid, _ in owners.get(key, []))]
            if len(eligible) >= limit or len(keys) < probe:
                return eligible[:limit]
        return find(limit, self._filename_owners(scoped=True).keys())

    def filename_keyword(self, query: str) -> list[int]:
        if self.prefilter and not filename_index_ready(self.conn):
            return []
        keys = self._filename_keys(
            lambda limit, name_keys: keyword_filenames(
                self.conn, query, tokenizer=self.s.tokenizer, limit=limit, name_keys=name_keys
            )
        )
        return self._filename_mails(keys, self.keyword_names)

    def filename_vector(self, query: str) -> list[int]:
        if not filename_index_ready(self.conn):
            return []
        vector = self.encode(query)
        keys = self._filename_keys(
            lambda limit, name_keys: [
                key for key, _ in nearest_filenames(self.conn, vector, limit=limit, name_keys=name_keys)
            ]
        )
        return self._filename_mails(keys, self.similar_names)

    def thread_candidates(self, query: str, check_cancel: Callable[[], None]) -> list[dict[str, int | float]]:
        if (
            not _has_thread_index(self.conn)
            or self.conn.execute("SELECT 1 FROM thread_index LIMIT 1").fetchone() is None
        ):
            return []
        model = self.s.embedding.model_name
        eligible_json = None
        if self.prefilter:
            eligible: set[int] = set()
            for tid, mid in self.conn.execute("SELECT c.thread_id,tm.mail_id" + _THREAD_MEMBERS, (model,)):
                check_cancel()
                if tid not in eligible and self.allowed(mid):
                    eligible.add(tid)
            if not eligible:
                return []
            eligible_json = json.dumps(list(eligible))
        vector = sqlite_vec.serialize_float32(self.encode(query))
        # KNN의 k는 현재 카드와 필터를 통과한 스레드 안에서 센다.
        rows = self.conn.execute(
            _THREAD_VECTOR_SQL, (vector, THREAD_CANDIDATES, model, eligible_json, eligible_json)
        )
        return [
            {"thread_id": tid, "score": 1.0 - distance}
            for tid, distance in sorted(rows, key=lambda row: (row[1], row[0]))
        ]

    def chunk(self, chunk_id: int) -> str:
        if chunk_id not in self.chunk_texts:
            self.chunk_texts[chunk_id] = chunk_text(
                self.conn,
                chunk_id,
                count_tokens=self.s.embedding.count_tokens,
                cache=self.source_cache,
                skipped=self.skipped,
            )
        return self.chunk_texts[chunk_id]

    def row(self, mid: int) -> sqlite3.Row | None:
        if mid not in self.rows:
            self.rows[mid] = self.conn.execute(
                "SELECT m.*,s.state,tm.thread_id,b.new_body_md,b.signature_md FROM mail m"
                " JOIN mail_status s ON s.mail_id=m.id LEFT JOIN thread_member tm ON tm.mail_id=m.id"
                " LEFT JOIN mail_body b ON b.mail_id=m.id WHERE m.id=?",
                (mid,),
            ).fetchone()
        return self.rows[mid]

    def _mail_eligibility(self) -> tuple[str, tuple[str, ...]]:
        rules = [f"s.state IN {ELIGIBLE_MAIL_STATE}"]
        params = []
        if self.cutoff is not None:
            rules.append("(" + MAIL_STAMP + ") >= ?")
            params.append(self.cutoff)
        if self.filters.from_date:
            rules.append("substr(" + MAIL_STAMP + ",1,10) >= ?")
            params.append(self.filters.from_date)
        if self.filters.to_date:
            rules.append("substr(" + MAIL_STAMP + ",1,10) <= ?")
            params.append(self.filters.to_date)
        if self.mail_ids is not None:
            rules.append("m.id IN (SELECT value FROM json_each(?))")
            params.append(json.dumps(sorted(self.mail_ids)))
        if self.addresses:
            self.conn.create_function("mailmgr_search_casefold", 1, str.casefold, deterministic=True)
            rules.append(
                "(mailmgr_search_casefold(COALESCE(m.sender_address,'')) IN (SELECT value FROM json_each(?))"
                " OR EXISTS (SELECT 1 FROM recipient r WHERE r.mail_id=m.id"
                " AND mailmgr_search_casefold(COALESCE(r.address,'')) IN (SELECT value FROM json_each(?))))"
            )
            addresses = json.dumps(sorted(self.addresses))
            params.extend((addresses, addresses))
        sql = "SELECT m.id FROM mail m JOIN mail_status s ON s.mail_id=m.id WHERE " + " AND ".join(rules)  # noqa: S608
        return (with_carrier_matches(sql) if self.prefilter else sql), tuple(params)

    @cached_property
    def _scope_ids(self) -> set[int]:
        sql, params = self._mail_eligibility()
        return {int(row[0]) for row in self.conn.execute(sql, params)}

    @cached_property
    def _eligible_params(self) -> tuple[str, ...]:
        return (json.dumps(sorted(self._scope_ids)),)

    @cached_property
    def _carriers(self) -> dict[int, int]:
        return representative_carriers(self.conn)

    def allowed(self, mid: int) -> bool:
        if self.prefilter:
            return mid in self._scope_ids
        if mid not in self._allowed:
            sql, params = self._mail_eligibility()
            self._allowed[mid] = self.conn.execute(sql + " AND m.id=?", (*params, mid)).fetchone() is not None
        return self._allowed[mid]

    @cached_property
    def _broad_filter(self) -> bool:
        # 표본은 실행 방법만 정한다. 필요한 적격 후보 수가 차지 않으면 언제나 범위를 직접 적용한다.
        first, last = self.conn.execute(
            "SELECT (SELECT min(id) FROM mail), (SELECT max(id) FROM mail)"
        ).fetchone()
        if first is None:
            return False
        sample_size = 16
        positions = [first + (last - first) * i // (sample_size - 1) for i in range(sample_size)]
        sample = self.conn.execute(
            "SELECT DISTINCT (SELECT id FROM mail WHERE id >= value ORDER BY id LIMIT 1) FROM json_each(?)",
            (json.dumps(positions),),
        ).fetchall()
        return sum(self.allowed(mid) for (mid,) in sample) * sample_size >= len(sample) * (sample_size - 1)

    def _keyword_rows(self, expression: str) -> list[sqlite3.Row]:
        order = " ORDER BY score,d.mail_id LIMIT ?"
        args = (*self.s.tuning.bm25, expression)
        limit = self.s.tuning.candidates
        if self.prefilter and self._broad_filter:
            probe = _probe_limit(limit)
            rows = self.conn.execute(
                "WITH ranked AS MATERIALIZED (" + _KEYWORD_RANK + order + ")"  # noqa: S608
                " SELECT d.mail_id,d.docid,(SELECT count(*) FROM ranked) AS scanned FROM ranked d"
                " WHERE d.mail_id IN (" + _ELIGIBLE_IDS + ")" + order,
                (*args, probe, *self._eligible_params, limit),
            ).fetchall()
            if len(rows) == limit or (rows and rows[0]["scanned"] < probe):
                return rows
        scope = " AND d.mail_id IN (" + _ELIGIBLE_IDS + ")" if self.prefilter else ""
        params = self._eligible_params if self.prefilter else ()
        return self.conn.execute(_KEYWORD_RANK + scope + order, (*args, *params, limit)).fetchall()

    def keyword(self, query: str) -> list[int]:
        expression = keyword_expression(self.s.tokenizer, query, attachments=self.attachments)
        if not expression:
            return []
        rows = self._keyword_rows(expression)
        if not rows:
            return []
        words = self.s.tokenizer(query).split()
        fields_to_check = (
            ("subject", "body", "attachments", "grams", "file_grams")
            if self.attachments
            else ("subject", "body", "grams")
        )
        field_expressions = [
            (
                field,
                " OR ".join(self.s.tokenizer.gram_phrases(query, (field,)))
                if field in {"grams", "file_grams"}
                else _word_expression(field, words),
            )
            for field in fields_to_check
        ]
        result = []
        hit_fields = {}
        for row in rows:
            mid = int(row["mail_id"])
            if not self.prefilter and not self.allowed(mid):
                continue
            result.append(mid)
            hit_fields[int(row["docid"])] = self.fields.setdefault(mid, [])
        for field, expr in field_expressions:
            if expr:
                missing = {docid for docid, fields in hit_fields.items() if field not in fields}
                for docid in self._keyword_field_hits(expr, missing):
                    hit_fields[docid].append(field)
        return result

    def _keyword_field_hits(self, expression: str, docids: set[int]) -> set[int]:
        if not docids:
            return set()
        first, last = min(docids), max(docids)
        if last - first < 4 * len(docids):
            rows = self.conn.execute(
                "SELECT rowid FROM mail_fts WHERE mail_fts MATCH ? AND rowid BETWEEN ? AND ?",
                (expression, first, last),
            )
            return docids.intersection(row[0] for row in rows)
        return {
            docid
            for docid in docids
            if self.conn.execute(
                "SELECT 1 FROM mail_fts WHERE rowid=? AND mail_fts MATCH ?", (docid, expression)
            ).fetchone()
        }

    def exact_identifiers(
        self, identifiers: set[str], limit: int, check_cancel: Callable[[], None]
    ) -> list[int]:
        scores: dict[int, float] = {}
        matched_fields: dict[int, set[str]] = {}
        for identifier in sorted(identifiers):
            check_cancel()
            expression = _word_expression(WORD_COLUMNS[self.attachments], (identifier,))
            # 정렬 없이 읽어 흔한 코드의 원천을 한도보다 더 확인하지 않는다.
            rows = self.conn.execute(
                "SELECT d.mail_id,d.docid,bm25(mail_fts,?,?,?,?,?) FROM mail_fts"
                " JOIN fts_doc d ON d.docid=mail_fts.rowid WHERE mail_fts MATCH ? AND d.live=1",
                (*self.s.tuning.bm25, expression),
            )
            matches: list[tuple[int, str, float]] = []
            for mid, docid, score in rows:
                check_cancel()
                if not self.allowed(mid):
                    continue
                field = self._exact_identifier_field(mid, docid, identifier)
                if field is not None:
                    matches.append((mid, field, score))
                    if len(matches) > self.s.tuning.exact_identifier_max_matches:
                        break
            else:
                for mid, field, score in matches:
                    scores[mid] = scores.get(mid, 0.0) + score
                    matched_fields.setdefault(mid, set()).add(field)
        exact = sorted(scores, key=lambda mid: (scores[mid], mid))[:limit]
        for mid in exact:
            fields = self.fields.setdefault(mid, [])
            fields.extend(sorted(matched_fields[mid].difference(fields)))
        return exact

    def _exact_identifier_field(self, mid: int, docid: int, identifier: str) -> str | None:
        def matches(field: str, text: str) -> bool:
            # FTS5 구절만으로는 연결 기호와 이웃 낱말의 경계를 구별할 수 없다.
            return (
                identifier in identifier_tokens(text)
                and self.conn.execute(
                    "SELECT 1 FROM mail_fts WHERE rowid=? AND mail_fts MATCH ?",
                    (docid, _word_expression(field, (identifier,))),
                ).fetchone()
                is not None
            )

        row = self.row(mid)
        if row is None:
            return None
        if matches("subject", row["subject"] or ""):
            return "subject"
        body = without_signature(row["new_body_md"] or "", row["signature_md"] or "")
        if matches("body", _keyword_body(body, quote_blocks(self.conn, mid).get(mid, ()))):
            return "body"
        if self.attachments:
            for kind, digest, name in _files(self.conn, mid):
                if matches("attachments", name):
                    return "attachments"
                _, _, _, description, content, _ = _file_raw_input(self.conn, kind, digest, name)
                text = source_text("attachment_text", content)
                if identifier not in identifier_tokens(text) and identifier not in identifier_tokens(
                    description
                ):
                    continue
                with suppress(EmbeddingNotReady):
                    keywords = self.s.tokenizer.file_keywords(
                        text, description, self.s.embedding.count_tokens
                    )
                    if matches("attachments", keywords):
                        return "attachments"
        return None

    def _vector_rows(self, vector: bytes, limit: int, *, scoped: bool) -> list[sqlite3.Row]:
        sql = _VECTOR_BASE
        params: tuple[str, ...] = ()
        if scoped:
            source = _MAIL_CHUNKS + " UNION ALL " + _SHARED_CHUNKS if self.attachments else _MAIL_CHUNKS
            sql = "WITH eligible_mail AS (" + _ELIGIBLE_IDS + ") " + sql
            sql += " AND v.chunk_id IN (" + source + ")"
            params = self._eligible_params
        if not self.attachments:
            sql += " AND v.owner_kind='mail'"
        return self.conn.execute(sql + " ORDER BY v.distance", (*params, vector, limit)).fetchall()

    def vector(self, query: str) -> list[int]:
        if self.conn.execute("SELECT 1 FROM index_chunk LIMIT 1").fetchone() is None:
            return []
        vector = sqlite_vec.serialize_float32(self.encode(query))

        def rank_mails(rows: list[sqlite3.Row], limit: int) -> tuple[list[int], dict[int, int], int]:
            distances: dict[int, float] = {}
            best_chunks: dict[int, int] = {}
            eligible = 0
            for chunk in rows:
                if chunk["owner_kind"] == "mail":
                    mids = [int(chunk["owner_key"])]
                else:
                    mids = [
                        int(r[0])
                        for r in self.conn.execute(
                            "SELECT mail_id FROM content_attachment WHERE blob_hash=?"
                            " UNION SELECT mail_id FROM content_body_image WHERE blob_hash=?"
                            " UNION SELECT mail_id FROM content_archive_member"
                            " WHERE member_hash=? AND status='ok'",
                            (chunk["owner_key"], chunk["owner_key"], chunk["owner_key"]),
                        )
                    ]
                owners = [mid for mid in mids if self.allowed(mid)]
                for mid in owners:
                    distances.setdefault(mid, float(chunk["distance"]))
                    best_chunks.setdefault(mid, int(chunk["id"]))
                eligible += bool(owners)
                if eligible == limit:
                    break
            ranked = sorted(distances, key=lambda mid: (distances[mid], mid))[: self.s.tuning.candidates]
            return ranked, best_chunks, eligible

        def find(limit: int) -> tuple[list[int], dict[int, int]]:
            if self.prefilter and self._broad_filter:
                probe = _probe_limit(limit)
                rows = self._vector_rows(vector, probe, scoped=False)
                ranked, chunks, eligible = rank_mails(rows, limit)
                if eligible == limit or len(rows) < probe:
                    return ranked, chunks
            ranked, chunks, _ = rank_mails(self._vector_rows(vector, limit, scoped=self.prefilter), limit)
            return ranked, chunks

        result, best_chunks = find(self.s.tuning.vector_chunks)
        if len(result) < self.s.tuning.minimum_filtered:
            result, best_chunks = find(self.s.tuning.wider_chunks)
        for rank, mid in enumerate(result, 1):
            if mid not in self.chunks or rank < self.chunks[mid][0]:
                self.chunks[mid] = (rank, best_chunks[mid])
        return result

    def expand(self, ranking: list[int], query: str) -> list[int]:
        seeds = [r for mid in ranking[: self.s.tuning.expansion_seeds] if (r := self.row(mid)) is not None]
        threads = {r["thread_id"] for r in seeds if r["thread_id"] is not None}
        senders = {r["sender_address"] for r in seeds if r["sender_address"]}
        matched: set[int] = set()
        expression = keyword_expression(self.s.tokenizer, query, attachments=self.attachments)
        if expression:
            for sender in sorted(senders):
                matched.update(
                    int(row[0])
                    for row in self.conn.execute(
                        "SELECT d.mail_id FROM mail_fts JOIN fts_doc d ON d.docid=mail_fts.rowid"
                        " JOIN mail m ON m.id=d.mail_id WHERE mail_fts MATCH ? AND d.live=1"
                        " AND m.sender_address=? ORDER BY bm25(mail_fts,?,?,?,?,?) LIMIT ?",
                        (expression, sender, *self.s.tuning.bm25, self.s.tuning.expansion_limit),
                    )
                )
        candidates: list[int] = []
        for thread in sorted(threads):
            candidates.extend(
                int(r[0])
                for r in self.conn.execute(
                    "SELECT mail_id FROM thread_member WHERE thread_id=? ORDER BY mail_id", (thread,)
                )
            )
        for mid in sorted(matched):
            row = self.row(mid)
            if row is not None and row["sender_address"] in senders and row["thread_id"] not in threads:
                candidates.append(mid)
        return [mid for mid in dict.fromkeys(candidates) if mid not in ranking and self.allowed(mid)][
            : self.s.tuning.expansion_limit
        ]

    def text(self, mid: int, query: str) -> str:
        if mid in self.texts:
            return self.texts[mid]
        chunk_id = self.chunks[mid][1] if mid in self.chunks else None
        if chunk_id is None or self.fields.get(mid):
            # 키워드만 맞았거나 벡터보다 인용의 낱말이 더 잘 맞으면 그 조각을 보여 준다.
            candidates = self.conn.execute(
                "SELECT id FROM index_chunk WHERE (owner_kind='mail' AND owner_key=?"
                " AND (? IS NULL OR part='quote'))"
                " OR (? IS NULL AND owner_kind IN ('attachment','image') AND owner_key IN"
                " (SELECT blob_hash FROM content_attachment WHERE mail_id=? UNION"
                " SELECT blob_hash FROM content_body_image WHERE mail_id=? UNION"
                " SELECT member_hash FROM content_archive_member"
                " WHERE mail_id=? AND status='ok' AND member_hash IS NOT NULL)) ORDER BY id",
                (str(mid), chunk_id, chunk_id, mid, mid, mid),
            ).fetchall()
            best = -1
            terms = self.s.tokenizer(query).casefold().split()
            if chunk_id is not None and candidates:
                with suppress(StaleChunk, KeyError):
                    selected = self.chunk(chunk_id).casefold()
                    best = sum(term in selected for term in terms)
            for candidate in candidates:
                try:
                    text = self.chunk(candidate[0])
                except (StaleChunk, KeyError):
                    continue
                score = sum(term in text.casefold() for term in terms)
                if score > best:
                    best, chunk_id = score, int(candidate[0])
        location: dict[str, Any] | None = None
        if chunk_id is not None:
            try:
                text = self.chunk(chunk_id)
                location_row = self.conn.execute(
                    "SELECT id,owner_kind,owner_key,part,start,end FROM index_chunk WHERE id=?", (chunk_id,)
                ).fetchone()
                location = dict(location_row) if location_row else None
            except (StaleChunk, KeyError):
                text = "다시 색인 필요"
                location = {"chunk_id": chunk_id, "stale": True}
        else:
            row = self.row(mid)
            text = (
                clean_text(without_signature(row["new_body_md"] or "", row["signature_md"] or ""))
                if row
                else ""
            )
        self.texts[mid], self.locations[mid] = text, location
        return text

    def other_chunks(
        self, mid: int, vector: bytes | None, limit: int, check_cancel: Callable[[], None]
    ) -> list[dict[str, Any]]:
        """같은 메일의 색인 조각만 주 질의 벡터로 정렬한다."""
        location = self.locations.get(mid) or {}
        rows = self.conn.execute(
            "SELECT c.id,c.owner_kind,c.owner_key,c.part,c.start,c.end,"
            " CASE WHEN :vector IS NOT NULL AND c.embed_model=:model AND v.embedding IS NOT NULL"
            " THEN vec_distance_cosine(v.embedding,:vector) END AS distance"
            " FROM index_chunk c LEFT JOIN chunk_vec v ON v.chunk_id=c.id"
            " WHERE c.id!=:matched AND ((c.owner_kind='mail' AND c.owner_key=:owner)"
            " OR (:attachments AND c.owner_kind IN ('attachment','image') AND c.owner_key IN"
            " (SELECT blob_hash FROM content_attachment WHERE mail_id=:mid UNION"
            " SELECT blob_hash FROM content_body_image WHERE mail_id=:mid UNION"
            " SELECT member_hash FROM content_archive_member"
            " WHERE mail_id=:mid AND status='ok' AND member_hash IS NOT NULL)))"
            " ORDER BY distance IS NULL,distance,CASE c.owner_kind WHEN 'mail' THEN 0"
            " WHEN 'attachment' THEN 1 ELSE 2 END,c.part,c.id",
            dict(
                vector=vector,
                model=self.s.embedding.model_name,
                matched=location.get("id", -1),
                owner=str(mid),
                mid=mid,
                attachments=self.attachments,
            ),
        )
        result: list[dict[str, Any]] = []
        for row in rows:
            check_cancel()
            if (
                "id" not in location
                and row["owner_kind"] == "mail"
                and row["start"] == 0
                and row["part"] == location.get("part", "mail_body")
            ):
                # 위치 없는 맞은 조각은 원천 처음부터 보내므로 첫 구간을 반복하지 않는다.
                continue
            try:
                self.chunk(row["id"])
            except EmbeddingNotReady:
                # 키워드 때는 토크나이저 준비를 기다리지 않고 어댑터에서 현재 원문을 자른다.
                pass
            except (StaleChunk, KeyError):
                continue
            chunk = dict(row)
            distance = chunk.pop("distance")
            chunk["distance_rank"] = len(result) + 1 if distance is not None else None
            result.append(chunk)
            if len(result) == limit:
                break
        return result

    def attachment_names(self, mid: int, query: str) -> list[str]:
        terms = self.s.tokenizer(query).casefold().split()
        location = self.locations.get(mid)
        key = (
            location.get("owner_key")
            if location and location.get("owner_kind") in {"attachment", "image"}
            else None
        )
        names: list[str] = []
        for kind, digest, name in _files(self.conn, mid):
            _kind, _key, _name, description, content, _part = _file_raw_input(self.conn, kind, digest, name)
            searchable = " ".join(
                (name, description, attachment_prefix(content, self.s.embedding.count_tokens))
            )
            if (digest == key or any(term in searchable.casefold() for term in terms)) and name not in names:
                names.append(name)
        return names

    def document(self, mid: int, query: str) -> str:
        row = self.row(mid)
        text = self.text(mid, query)
        # 조각 머리말까지 포함해 모델 토크나이저 기준 500토큰으로 제한한다.
        if self.s.embedding.count_tokens(text) > self.s.tuning.document_tokens:
            lo, hi = 0, len(text)
            while lo < hi:
                at = (lo + hi + 1) // 2
                if self.s.embedding.count_tokens(text[:at]) <= self.s.tuning.document_tokens:
                    lo = at
                else:
                    hi = at - 1
            text = text[:lo]
        return "\n".join(
            [
                str(row["subject"] or "") if row else "",
                str(row["sender_name"] or row["sender_address"] or "") if row else "",
                text,
                *self.attachment_names(mid, query),
            ]
        )

    def item(self, mid: int, score: float, query: str) -> dict[str, object]:
        row = self.row(mid)
        if row is None:
            raise LookupError("메일 없음")
        try:
            text = self.text(mid, query)
            names = self.attachment_names(mid, query)
            location = self.locations.get(mid)
            if location and location.get("part") == "quote":
                source = quote_text(quote_blocks(self.conn, mid).get(mid, ()))
                text = source[location["start"] : location["end"]]
        except EmbeddingNotReady:
            # 키워드 첫 결과가 청크 재구성의 모델 토크나이저를 다시 기다리지 않게 한다.
            # 위치 검증을 근사 토큰 수로 대신하지 않고 현재 본문의 미리보기를 먼저 낸다.
            text = clean_text(without_signature(row["new_body_md"] or "", row["signature_md"] or ""))
            quoted = quote_text(quote_blocks(self.conn, mid).get(mid, ()))
            terms = self.s.tokenizer(query).casefold().split()
            location = None
            if sum(term in quoted.casefold() for term in terms) > sum(
                term in text.casefold() for term in terms
            ):
                text = quoted
                location = {"owner_kind": "mail", "part": "quote"}
            names = (
                list(dict.fromkeys(name for _, _, name in _files(self.conn, mid))) if self.attachments else []
            )
            self.locations[mid] = location
        if self.attachments:
            for name in (*self.keyword_names.get(mid, ()), *self.similar_names.get(mid, ())):
                if name not in names:
                    names.append(name)
        return {
            "mail_id": mid,
            "carrier_mail_id": self._carriers.get(mid) if row["is_restored"] else None,
            "restored": bool(row["is_restored"]),
            "thread_id": row["thread_id"],
            "subject": row["subject"] or "",
            "sender_name": row["sender_name"],
            "sender_address": row["sender_address"],
            "date": row["sent_at"] if row["is_restored"] else (row["received_at"] or row["sent_at"]),
            "record_only": row["state"] == "record_only",
            "score": score,
            "preview": preview(text, self.s.tokenizer(query).split(), self.s.tuning.preview_chars),
            "matched_fields": self.fields.get(mid, []),
            "attachments": names,
            "location": self.locations.get(mid),
        }
