from __future__ import annotations

import sqlite3
from contextlib import closing
from dataclasses import replace

import pytest
import sqlite_vec

from mailmgr.core.store import Store
from mailmgr.features.search.domain.query import TUNING, Filters, parse_filters
from mailmgr.features.search.query import SearchService, _Request
from mailmgr.features.triage.service import set_override

from .conftest import FakeEmbedding, add_attachment, add_mail

QUERY = "review"
DAY = "2026-06-01"
NEAR = sqlite_vec.serialize_float32([1.0, 0.0] + [0.0] * 1022)
FAR = sqlite_vec.serialize_float32([0.0, 1.0] + [0.0] * 1022)


class QueryEmbedding(FakeEmbedding):
    def encode_query(self, text: str) -> list[float]:
        return [1.0] + [0.0] * 1023


def add_corpus(conn: sqlite3.Connection, count: int, *, eligible: int = 1) -> None:
    ids = range(1, count + 1)
    conn.executemany(
        "INSERT INTO mail(id,subject,received_at,created_at) VALUES (?,'Review',?,'2026-01-01')",
        ((mid, DAY if mid > count - eligible else "2026-01-01") for mid in ids),
    )
    conn.executemany(
        "INSERT INTO triage_override(mail_id,state,created_at) VALUES (?,'indexed',?)",
        ((mid, DAY) for mid in ids),
    )
    conn.executemany("INSERT INTO mail_fts(rowid,subject) VALUES (?,'review')", ((mid,) for mid in ids))
    conn.executemany("INSERT INTO fts_doc VALUES (?,?,1)", ((mid, mid) for mid in ids))
    conn.executemany(
        "INSERT INTO index_source(owner_kind,owner_key,input_hash,triage_state,embed_model,indexed_at)"
        " VALUES ('mail',?,'','indexed',?,?)",
        ((str(mid), FakeEmbedding.model_name, DAY) for mid in ids),
    )
    conn.executemany(
        "INSERT INTO index_chunk(id,owner_kind,owner_key,seq,part,start,end,token_count,embed_model)"
        " VALUES (?,'mail',?,0,'mail_body',0,1,1,?)",
        ((mid, str(mid), FakeEmbedding.model_name) for mid in ids),
    )
    conn.executemany(
        "INSERT INTO chunk_vec VALUES (?,?,'mail','indexed')",
        ((mid, NEAR if mid <= count - eligible else FAR) for mid in ids),
    )


@pytest.mark.parametrize("mode", ["keyword", "vector"])
def test_mail_ids_prefilter_limits_candidates(store: Store, mode: str) -> None:
    with store.batch() as conn:
        add_corpus(conn, 3, eligible=3)
    service = SearchService(QueryEmbedding())
    options = dict(mode=mode, rewrite=False, rerank=False)

    assert set(service.search(store.writer, QUERY, **options)["mail_ids"]) == {1, 2, 3}
    assert service.search(store.writer, QUERY, mail_ids={2}, **options)["mail_ids"] == [2]
    assert service.search(store.writer, QUERY, mail_ids=set(), **options)["mail_ids"] == []


@pytest.mark.parametrize("mode", ["keyword", "vector"])
@pytest.mark.parametrize("filter_kind", ["date", "people", "cutoff"])
def test_search_fills_limits_inside_active_range(store: Store, mode: str, filter_kind: str) -> None:
    target = TUNING.wider_chunks + 2
    with store.batch() as conn:
        add_corpus(conn, target)
        conn.execute("UPDATE mail SET sender_name='동명이인',sender_address='other@example.test' WHERE id=1")
        conn.execute(
            "UPDATE mail SET sender_name='동명이인',sender_address='STRASSE@example.test' WHERE id=?",
            (target,),
        )
        conn.execute(
            "INSERT INTO recipient(mail_id,seq,kind,name,address)"
            " VALUES (?,1,'bcc','동명이인','Straße@example.test')",
            (target,),
        )
    filters: dict[str, object] = {"from": DAY, "to": DAY} if filter_kind == "date" else {}
    if filter_kind == "people":
        # 다른 동명이인은 주소 해석에 남지만 현재 상태가 검색 대상에서 빠졌다.
        set_override(store.writer, 1, "excluded")
        filters = {"people": ["동명이인"]}
    service = SearchService(QueryEmbedding(), cutoff=lambda: DAY if filter_kind == "cutoff" else None)
    result = service.search(store.writer, QUERY, filters=filters, mode=mode, rewrite=False, rerank=False)
    assert result["mail_ids"] == [target]
    if filter_kind == "people":
        assert result["people"][0]["addresses"] == ["other@example.test", "strasse@example.test"]


@pytest.mark.parametrize("mode", ["keyword", "vector"])
def test_filename_candidates_limit_names_inside_date_and_ignore_inline_only(store: Store, mode: str) -> None:
    target = TUNING.filename_candidates + 2
    with store.batch() as conn:
        for mid in range(1, target + 1):
            add_mail(conn, mid)
            name = f"review {mid}.pdf"
            add_attachment(conn, mid, name=name)
            stamp = DAY if mid in {1, target} else "2026-01-01"
            conn.execute("UPDATE mail SET received_at=? WHERE id=?", (stamp, mid))
            conn.execute(
                "INSERT INTO filename_index VALUES (?,?,?,'',?,?)",
                (mid, name, name, FakeEmbedding.model_name, DAY),
            )
            conn.execute("INSERT INTO filename_fts(rowid,words) VALUES (?,'review')", (mid,))
            conn.execute("INSERT INTO filename_vec VALUES (?,?)", (mid, FAR if mid == target else NEAR))
        conn.execute("UPDATE attachment SET is_inline=1 WHERE mail_id=1")
        conn.execute("UPDATE attachment SET filename=? WHERE mail_id=?", (f"REVIEW  {target}.pdf", target))
        conn.execute(
            "INSERT INTO attachment(mail_id,ordinal,filename,method) VALUES (2,2,?,'file')",
            (f"review {target}.pdf",),
        )
    service = SearchService(QueryEmbedding(), tuning=replace(TUNING, filename_factor=1.0))
    result = service.search(
        store.writer, QUERY, filters={"from": DAY}, mode=mode, rewrite=False, rerank=False
    )
    assert result["mail_ids"] == [target]


@pytest.mark.parametrize("kind", ["attachment", "image"])
def test_vector_shared_chunk_qualifies_only_with_an_eligible_owner(store: Store, kind: str) -> None:
    with store.batch() as conn:
        for mid in (1, 2, 3):
            add_mail(conn, mid)
        conn.execute("UPDATE mail SET received_at=? WHERE id=2", (DAY,))
        for cid, digest, mids in [(1, "a" * 64, (1, 3)), (2, "b" * 64, (1, 2))]:
            for mid in mids:
                if kind == "attachment":
                    conn.execute(
                        "INSERT INTO attachment(mail_id,ordinal,blob_hash,method) VALUES (?,?,?,'file')",
                        (mid, cid, digest),
                    )
                else:
                    conn.execute("INSERT INTO body_image VALUES (?,?,?,'cid')", (mid, cid, digest))
            conn.execute(
                "INSERT INTO index_source VALUES (?,?, '', 'indexed', ?, ?, '')",
                (kind, digest, FakeEmbedding.model_name, DAY),
            )
            conn.execute(
                "INSERT INTO index_chunk VALUES (?,?,?,0,?,0,1,1,?)",
                (
                    cid,
                    kind,
                    digest,
                    "image_text" if kind == "image" else "attachment_text",
                    FakeEmbedding.model_name,
                ),
            )
            conn.execute(
                "INSERT INTO chunk_vec VALUES (?,?,?,'indexed')", (cid, NEAR if cid == 1 else FAR, kind)
            )
    tuning = replace(TUNING, vector_chunks=1, wider_chunks=1, minimum_filtered=1)
    service = SearchService(QueryEmbedding(), tuning=tuning)
    result = service.search(store.writer, QUERY, filters={"from": DAY}, mode="vector", rewrite=False)
    assert result["mail_ids"] == [2]
    hidden = service.search(store.writer, QUERY, filters={"from": DAY}, mode="vector", attachments=False)
    assert hidden["mail_ids"] == []


def test_prefilter_and_allowed_agree_on_legacy_boundaries(store: Store) -> None:
    with store.batch() as conn:
        add_corpus(conn, 10, eligible=10)
        conn.execute("UPDATE mail SET sender_address='Straße@example.test'")
        conn.execute("UPDATE mail SET received_at=NULL WHERE id=1")
        conn.execute("UPDATE mail SET received_at='',sent_at=? WHERE id=2", (DAY,))
        conn.execute("UPDATE mail SET sent_at='2026-07-01' WHERE id=3")
        conn.execute("UPDATE mail SET received_at='2026-05-31',sent_at=? WHERE id=4", (DAY,))
        conn.execute("UPDATE mail SET received_at='2026-06-01T09:59:59Z' WHERE id=5")
        conn.execute("UPDATE mail SET received_at='2026-06-01T10:00:00Z',sender_address=NULL WHERE id=6")
        conn.execute(
            "INSERT INTO recipient(mail_id,seq,kind,address) VALUES (6,1,'cc','STRASSE@example.test')"
        )
        conn.execute("UPDATE mail SET is_restored=1 WHERE id=7")
        set_override(conn, 8, "excluded")
        set_override(conn, 9, "record_only")
        conn.execute("UPDATE mail SET sender_address=NULL WHERE id=10")
    service = SearchService(QueryEmbedding())
    conn = store.writer
    for raw, cutoff, expected in (
        ({}, None, set(range(1, 11)) - {8}),
        ({"to": DAY}, None, {2, 3, 4, 5, 6, 9, 10}),
        ({"from": DAY, "to": DAY, "people": ["straße"]}, None, {2, 3, 5, 6, 9}),
        ({"from": DAY}, "2026-06-01T10:00:00Z", {6}),
        ({"from": DAY, "people": ["존재하지 않음"]}, None, {2, 3, 5, 6, 9, 10}),
    ):
        filters = parse_filters(raw)
        people = service._resolve_people(conn, filters)
        request = _Request(
            SearchService(QueryEmbedding(), cutoff=lambda value=cutoff: value), conn, filters, people
        )
        assert {mid for mid in range(1, 11) if request.allowed(mid)} == expected
        if filters != Filters():
            assert set(request.keyword(QUERY)) == expected
            assert set(request.vector(QUERY)) == expected


def test_broad_filter_falls_back_when_top_ranks_are_clustered_outside_range(store: Store) -> None:
    count = 1002
    with store.batch() as conn:
        add_corpus(conn, count, eligible=count)
        conn.execute("UPDATE mail SET received_at='2026-05-31' WHERE id <= 60")
        conn.execute("UPDATE chunk_vec SET embedding=? WHERE chunk_id <= 60", (NEAR,))
        for mid in range(1, 62):
            name = f"review {mid}.pdf"
            add_attachment(conn, mid, name=name)
            conn.execute(
                "INSERT INTO filename_index VALUES (?,?,?,'',?,?)",
                (mid, name, name, FakeEmbedding.model_name, DAY),
            )
            conn.execute("INSERT INTO filename_fts(rowid,words) VALUES (?,'review')", (mid,))
            conn.execute("INSERT INTO filename_vec VALUES (?,?)", (mid, NEAR if mid < 61 else FAR))
    tuning = replace(TUNING, vector_chunks=20, wider_chunks=20)
    with closing(store.reader()) as conn:
        conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 16)
        request = _Request(SearchService(QueryEmbedding(), tuning=tuning), conn, Filters(from_date=DAY), [])
        assert request._broad_filter
        assert request.keyword(QUERY) == list(range(61, 61 + TUNING.candidates))
        vector = request.vector(QUERY)
        assert len(vector) == tuning.vector_chunks and min(vector) > 60
        assert request.filename_keyword(QUERY) == request.filename_vector(QUERY) == [61]
        for limit, expected in ((0, 0), (4096, TUNING.candidates)):
            edge = replace(tuning, vector_chunks=limit, minimum_filtered=0, filename_candidates=limit)
            request = _Request(SearchService(QueryEmbedding(), tuning=edge), conn, Filters(from_date=DAY), [])
            assert len(request.vector(QUERY)) == expected
            assert request.filename_vector(QUERY) == ([61] if limit else [])


def test_default_search_keeps_bm25_cutoff_and_equal_score_order(store: Store) -> None:
    with store.batch() as conn:
        add_corpus(conn, TUNING.candidates + 2)
        conn.execute("UPDATE mail SET is_restored=1 WHERE id=1")
        set_override(conn, 2, "excluded")
    service = SearchService(QueryEmbedding())
    for raw in (None, {}, {"people": ["존재하지 않음"]}):
        result = service.search(store.writer, QUERY, filters=raw, mode="keyword", rewrite=False)
        assert result["mail_ids"] == [1, *range(3, TUNING.candidates + 1)]
        vector = service.search(store.writer, QUERY, filters=raw, mode="vector", rewrite=False)
        assert vector["mail_ids"] == [1, *range(3, TUNING.candidates + 2)]
