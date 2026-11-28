from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import replace
from datetime import date
from itertools import count
from pathlib import Path
from threading import Event, Thread
from time import perf_counter

import pytest

from mailmgr.core.embedding import EmbeddingNotReady
from mailmgr.core.jobs import GpuLease
from mailmgr.core.store import Store
from mailmgr.features.search.domain.query import TUNING
from mailmgr.features.search.query import SearchService
from mailmgr.features.triage.service import set_override

from .conftest import FakeEmbedding, add_attachment, add_mail, indexer, run_index
from .test_thread_index import add_card


class FakeReranker:
    model_name = "fake-reranker"

    def __init__(self) -> None:
        self.documents: list[str] = []
        self.unloads = 0

    def score(self, query: str, documents: Sequence[str]) -> list[float]:
        self.documents = list(documents)
        return [float("special" in d) for d in documents]

    def unload(self) -> None:
        self.unloads += 1


def populated(store: Store) -> FakeEmbedding:
    with store.batch() as conn:
        add_mail(conn, 1, body="예산 프로젝트 검토 결과와 회의 일정을 길게 공유합니다.")
        add_mail(conn, 2, "record_only", body="예산 프로젝트 담당자와 다음 회의의 결정을 공유합니다.")
        add_mail(conn, 3, body="Budget review approved for the next special project meeting.")
        conn.execute("UPDATE mail SET received_at='2026-03-01T10:00:00Z',sender_address='a@test' WHERE id=1")
        conn.execute("UPDATE mail SET received_at='2026-04-01T10:00:00Z',sender_address='b@test' WHERE id=2")
        conn.execute("UPDATE mail SET sent_at='2026-03-20T10:00:00Z',sender_address='c@test' WHERE id=3")
        conn.execute(
            "INSERT INTO recipient(mail_id,seq,kind,name,address) VALUES(2,1,'to','박지훈','park@test')"
        )
    fake = FakeEmbedding()
    run_index(indexer(store, fake)[0])
    return fake


def test_search_returns_thread_candidates_without_changing_mail_ranking(store: Store) -> None:
    fake = populated(store)
    with store.batch() as conn:
        for mid in (1, 2, 3):
            add_card(conn, 10 * mid, (mid,), method="rule")
    run_index(indexer(store, fake)[0])
    service = SearchService(fake)
    question = "합성 검토 20\n시험 승인 요약\n합성 메일 2 기록"
    before = service.search(store.writer, question, rewrite=False, rerank=False)
    store.writer.execute("UPDATE thread_card SET method='llm'")
    run_index(indexer(store, fake)[0])
    fake.calls.clear()
    after = service.search(store.writer, question, rewrite=False, rerank=False)
    assert before["mail_ids"] == after["mail_ids"]
    assert before["items"] == after["items"]
    assert before["threads"] == []
    assert {row["thread_id"] for row in after["threads"]} == {10, 20, 30}
    assert after["threads"][0] == {"thread_id": 20, "score": pytest.approx(1.0)}
    assert fake.calls == [[question]]


def test_deleted_card_is_not_returned_before_next_index_run(store: Store) -> None:
    fake = populated(store)
    with store.batch() as conn:
        add_card(conn, 10, (1,))
    run_index(indexer(store, fake)[0])
    service = SearchService(fake)
    assert service.search(store.writer, "프로젝트", mode="vector")["threads"][0]["thread_id"] == 10
    store.writer.execute("DELETE FROM thread_card WHERE thread_id=10")
    assert store.writer.execute("SELECT count(*) FROM thread_vec").fetchone()[0] == 1
    assert service.search(store.writer, "프로젝트", mode="vector")["threads"] == []


def test_thread_candidates_respect_filters_and_excluded_mails(store: Store) -> None:
    with store.batch() as conn:
        for mid in range(1, 12):
            add_mail(conn, mid, "record_only" if mid == 1 else "indexed")
            add_card(conn, mid, (mid,))
        conn.execute("UPDATE mail SET received_at='2026-02-05',sender_address='team@test'")
        conn.execute("UPDATE mail SET sender_address='other@test' WHERE id=2")
        conn.execute("UPDATE mail SET received_at='2026-01-05' WHERE id=3")
        conn.execute("UPDATE mail SET received_at=NULL WHERE id=4")
        conn.execute("UPDATE mail SET sender_address='other@test' WHERE id=6")
        conn.execute("INSERT INTO recipient(mail_id,seq,kind,address) VALUES(6,1,'to','team@test')")
    fake = FakeEmbedding()
    run_index(indexer(store, fake)[0])
    for mid in range(7, 12):
        set_override(store.writer, mid, "excluded")
    service = SearchService(fake)
    result = service.search(
        store.writer,
        "프로젝트",
        filters={"from": "2026-02-01", "to": "2026-02-28", "people": ["team@test"]},
        mode="vector",
    )
    assert {row["thread_id"] for row in result["threads"]} == {1, 5, 6}
    assert len(service.search(store.writer, "프로젝트", mode="vector")["threads"]) == 5


def test_keyword_only_search_has_no_thread_candidates(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = populated(store)
    with store.batch() as conn:
        add_card(conn, 10, (1,))
        conn.execute("UPDATE thread_card SET summary='가나다라마바합성' WHERE thread_id=10")
    run_index(indexer(store, fake)[0])
    service = SearchService(fake)
    fake.calls.clear()
    result = service.search(store.writer, "가나다라마바합성", mode="keyword")
    assert result["mail_ids"] == result["threads"] == []
    assert fake.calls == []

    def unavailable(_query: str) -> list[float]:
        raise EmbeddingNotReady()

    monkeypatch.setattr(fake, "encode_query", unavailable)
    fallback = service.search(store.writer, "예산", mode="hybrid", rewrite=False)
    assert fallback["threads"] == []
    assert fallback["mail_ids"] == [1, 2]
    assert "vector" in fallback["skipped"]


def test_filters_people_dates_and_unknown_chips(store: Store) -> None:
    fake = populated(store)
    service = SearchService(fake)
    result = service.search(
        store.writer,
        "예산",
        mode="keyword",
        rewrite=False,
        rerank=False,
        filters={"from": "2026-03-01", "to": "2026-03-31", "people": ["a@test", "없음"]},
    )
    assert result["mail_ids"] == [1]
    assert result["people"][1] == {"text": "없음", "addresses": [], "found": False}
    result = service.search(
        store.writer, "예산", mode="keyword", rewrite=False, rerank=False, filters={"people": ["박지훈"]}
    )
    assert result["mail_ids"] == [2]
    assert result["items"][0]["record_only"]
    assert result["items"][0]["preview"]["highlights"]


def test_rewrite_reuse_chip_removal_and_cross_language(store: Store) -> None:
    fake = populated(store)
    calls: list[date] = []

    def rewrite(question: str, today: date) -> str:
        calls.append(today)
        return json.dumps(
            {
                "query": "예산",
                "variants": ["budget"],
                "filters": {"from": "2026-11-02", "to": "2026-11-08", "people": ["박지훈"]},
            }
        )

    service = SearchService(fake, rewrite_call=rewrite, today=lambda: date(2026, 11, 9))
    first = service.search(store.writer, "예산 승인", mode="keyword", rerank=False)
    assert first["mail_ids"] == [2]
    second = service.search(
        store.writer, "예산 승인", mode="keyword", previous_rewrite=first["rewrite"], filters={}, rerank=False
    )
    assert set(second["mail_ids"]) == {1, 2, 3}
    assert calls == [date(2026, 11, 9)]


def test_timeout_and_failed_rewrite_fall_back(store: Store) -> None:
    fake = populated(store)
    finish = Event()

    def blocked(question: str, today: date) -> str:
        finish.wait(1)
        return "{}"

    service = SearchService(
        fake,
        rewrite_call=blocked,
        tuning=replace(TUNING, rewrite_timeout=0.01),
        rewrite_clock=count(step=0.01).__next__,
    )
    try:
        result = service.search(store.writer, "예산", mode="keyword", rerank=False)
        assert set(result["mail_ids"]) == {1, 2}
        assert "시간 초과" in result["skipped"]["rewrite"]
    finally:
        finish.set()


@pytest.mark.timing
def test_rate_limited_runtime_rewrite_skips_immediately_preserving_first_results(
    store: Store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import mailmgr.app.search_runtime as runtime_module
    from core.test_llm_rate_limit import Clock, Factory
    from mailmgr.app.config import Settings
    from mailmgr.core.config import default_config_store
    from mailmgr.core.llm import (
        LlmGateway,
        MemoryCredentialStore,
        load_endpoint,
        load_stage,
        save_endpoint,
        save_stage,
    )

    fake = populated(store)
    config = default_config_store()
    ep = replace(load_endpoint(config, "ollama"), name="fake-api", rpm=1)
    save_endpoint(config, ep)
    save_stage(config, replace(load_stage(config, "query_rewrite"), endpoint=ep.name))
    clock = Clock()
    factory = Factory(clock)
    gw = LlmGateway(MemoryCredentialStore(), tmp_path, factory, rate_limiter=clock.limiter())
    assert gw.test_endpoint(ep, "fake")[0]
    monkeypatch.setattr(runtime_module, "LlmGateway", lambda *_, **__: gw)
    runtime = runtime_module.SearchRuntime(Settings(data_dir=store.data_dir))
    service = SearchService(fake, rewrite_call=runtime.rewrite)
    baseline = service.search(store.writer, "예산", mode="keyword", rewrite=False, rerank=False)
    tick = perf_counter()
    result = service.search(store.writer, "예산", mode="keyword", rerank=False)
    assert perf_counter() - tick < 0.5
    assert result["skipped"]["rewrite"] == "질의 변환 생략: 요청 한도"
    assert result["mail_ids"] == baseline["mail_ids"] and result["items"] == baseline["items"]
    assert len(factory.sent) == 1 and clock.sleeps == []


def test_stale_live_and_excluded_results_never_leak(store: Store) -> None:
    fake = populated(store)
    with store.batch() as conn:
        set_override(conn, 1, "excluded")
        conn.execute("INSERT INTO fts_doc(docid,mail_id,live) VALUES(999,1,0)")
        conn.execute("INSERT INTO mail_fts(rowid,subject) VALUES(999,'예산')")
    result = SearchService(fake).search(store.writer, "예산", rewrite=False, rerank=False)
    assert 1 not in result["mail_ids"]
    assert 2 in result["mail_ids"]


def test_shared_attachment_chunk_maps_to_all_mails_and_preview(store: Store) -> None:
    fake = populated(store)
    with store.batch() as conn:
        add_attachment(conn, 1)
        add_attachment(conn, 2)
    run_index(indexer(store, fake)[0])
    chunk = store.writer.execute("SELECT id FROM index_chunk WHERE owner_kind='attachment'").fetchone()[0]
    from mailmgr.features.search.service import chunk_text

    text = chunk_text(store.writer, chunk, count_tokens=fake.count_tokens)
    result = SearchService(fake, tuning=replace(TUNING, vector_chunks=1)).search(
        store.writer, text, mode="vector", rewrite=False, rerank=False
    )
    assert set(result["mail_ids"][:2]) == {1, 2}
    assert result["items"][0]["location"]["owner_kind"] == "attachment"
    assert result["items"][0]["attachments"] == ["일정.txt"]


def test_expansion_reranker_and_thread_folding(store: Store) -> None:
    fake = populated(store)
    with store.batch() as conn:
        conn.execute("INSERT INTO thread(id,title) VALUES(1,'시험')")
        conn.execute(
            "INSERT INTO thread_member(mail_id,thread_id,link_basis) VALUES(1,1,'root'),(3,1,'root')"
        )
    # 스레드 변경 뒤 조각 원천을 갱신한다.
    run_index(indexer(store, fake)[0])
    reranker = FakeReranker()
    result = SearchService(fake, reranker=reranker).search(store.writer, "예산", rewrite=False)
    assert result["mail_ids"][0] == 3
    assert len(reranker.documents) == 3
    assert result["items"][0]["more_in_thread"] == 1
    assert result["items"][0]["thread_matches"][0]["mail_id"] == 1


def test_exact_identifiers_survive_candidate_limits_reranking_and_thread_folding(store: Store) -> None:
    class TiedEmbedding(FakeEmbedding):
        def encode_documents(self, texts: Sequence[str]) -> list[list[float]]:
            return [[1.0, *([0.0] * 1023)] for _ in texts]

    with store.batch() as conn:
        for mid in range(1, 14):
            add_mail(conn, mid)
        conn.execute("UPDATE mail SET subject='PO 2024 0153' WHERE id=1")
        conn.execute("UPDATE mail SET subject='PO-2024-0153-A' WHERE id=2")
        conn.execute("UPDATE mail SET subject='납품po-2024-0153건' WHERE id IN (10,11,12)")
        conn.execute("INSERT INTO thread(id,title) VALUES(1,'시험')")
        conn.execute(
            "INSERT INTO thread_member(mail_id,thread_id,link_basis) VALUES(10,1,'root'),(11,1,'root')"
        )
    fake = TiedEmbedding()
    run_index(indexer(store, fake)[0])
    tuning = replace(TUNING, candidates=2, result_limit=4, page_size=1)
    reranker = FakeReranker()
    options = {"previous_rewrite": {"query": "전표 검수", "variants": []}}
    service = SearchService(fake, tuning=tuning, reranker=reranker)
    result = service.search(store.writer, "PO-2024-0153", **options)
    assert result["mail_ids"] == [10, 11, 12, 1]
    assert reranker.documents and all("납품po" not in text for text in reranker.documents)
    first = result["items"][0]
    assert first["mail_id"] == 10 and first["exact_identifier_rank"] == 1
    assert first["thread_matches"][0]["mail_id"] == 11
    assert first["thread_matches"][0]["exact_identifier_rank"] == 2
    second = service.search(store.writer, "PO-2024-0153", page=2, **options)["items"][0]
    assert second["mail_id"] == 12 and second["exact_identifier_rank"] == 3
    assert service.search(store.writer, "PO-2024-0153", mode="vector", **options)["mail_ids"] == [1, 2]

    baseline = SearchService(fake, tuning=replace(tuning, exact_identifier_limit=0), reranker=reranker)
    assert baseline.search(store.writer, "PO-2024-0153", **options)["mail_ids"] == [1, 2]
    without_identifier = service.search(store.writer, "납품 내역", rewrite=False)
    unchanged = baseline.search(store.writer, "납품 내역", rewrite=False)
    assert {k: v for k, v in without_identifier.items() if k != "timings"} == {
        k: v for k, v in unchanged.items() if k != "timings"
    }


def test_exact_identifier_respects_filters_and_attachment_option(store: Store) -> None:
    with store.batch() as conn:
        for mid in range(1, 9):
            add_mail(conn, mid)
        conn.execute("UPDATE mail SET received_at='2026-04-03T10:00:00Z', sender_address='team@test'")
        conn.execute("UPDATE mail SET subject='KR_2025/07' WHERE id <= 5")
        conn.execute("UPDATE mail SET received_at='2026-02-03T10:00:00Z' WHERE id=1")
        conn.execute("UPDATE mail SET received_at='2026-05-01T10:00:00Z' WHERE id=2")
        conn.execute("UPDATE mail SET sender_address='other@test' WHERE id=3")
        conn.execute("UPDATE mail_body SET new_body_md='본문 kr_2025/07건 승인' WHERE mail_id=6")
        add_attachment(conn, 7, name="kr_2025/07.pdf")
        add_attachment(conn, 8, key="b" * 64)
        conn.execute("UPDATE attachment_text SET text_md='첨부 KR_2025/07건' WHERE blob_hash=?", ("b" * 64,))
    fake = FakeEmbedding()
    run_index(indexer(store, fake)[0])
    store.writer.execute("UPDATE mail SET is_restored=1 WHERE id=4")
    set_override(store.writer, 5, "excluded")
    service = SearchService(fake, cutoff=lambda: "2026-03-01T00:00:00Z")
    options = {
        "mode": "keyword",
        "filters": {"from": "2026-01-01", "to": "2026-04-30", "people": ["team@test"]},
        "previous_rewrite": {"query": "납품", "variants": ["승인 KR_2025/07"]},
    }
    result = service.search(store.writer, "납품 내역", **options)  # type: ignore[arg-type]
    assert set(result["mail_ids"]) == {6, 7, 8}
    assert {hit["mail_id"] for hit in result["items"] if "exact_identifier_rank" in hit} == {6, 7, 8}
    result = service.search(store.writer, "납품 내역", attachments=False, **options)  # type: ignore[arg-type]
    assert result["mail_ids"] == [6] and result["items"][0]["exact_identifier_rank"] == 1


def test_exact_identifier_preserves_only_rare_codes_in_a_mixed_query(store: Store) -> None:
    with store.batch() as conn:
        for mid in range(1, 8):
            add_mail(conn, mid)
        conn.execute("UPDATE mail SET subject='MODEL2024' WHERE id IN (1,2,3,4)")
        conn.execute("UPDATE mail SET subject='판 표기 rev3 v2 yk4' WHERE id=5")
        conn.execute("UPDATE mail SET subject='발주서 DOC-59017' WHERE id=6")
        conn.execute("UPDATE mail SET subject='다음 발주서 DOC-59017-A' WHERE id=7")
    fake = FakeEmbedding()
    run_index(indexer(store, fake)[0])
    service = SearchService(fake)
    baseline = SearchService(fake, tuning=replace(TUNING, exact_identifier_limit=0))
    common = "MODEL2024 rev3 v2 yk4"
    result = service.search(store.writer, common, rewrite=False, rerank=False)
    old = baseline.search(store.writer, common, rewrite=False, rerank=False)
    assert {key: v for key, v in result.items() if key != "timings"} == {
        key: v for key, v in old.items() if key != "timings"
    }

    result = service.search(store.writer, f"{common} DOC-59017", rewrite=False, rerank=False)
    assert result["mail_ids"][0] == 6
    assert {
        hit["mail_id"]: hit["exact_identifier_rank"]
        for hit in result["items"]
        if "exact_identifier_rank" in hit
    } == {6: 1}


def test_build_lease_skips_without_waiting_and_unloads_on_handoff(store: Store) -> None:
    fake = populated(store)
    reranker = FakeReranker()
    lease = GpuLease({"reranker": reranker.unload, "embedding": fake.unload, "ollama": lambda: None})
    service = SearchService(fake, reranker=reranker, lease=lease)
    lease.acquire("embedding")
    result = service.search(store.writer, "예산", mode="keyword", rewrite=False)
    assert "야간" in result["skipped"]["reranker"] and not reranker.documents
    lease.release("embedding")
    result = service.search(store.writer, "예산", mode="keyword", rewrite=False)
    assert "reranker" not in result["skipped"]
    lease.acquire("ollama")
    assert reranker.unloads == 1
    lease.release("ollama")


def test_busy_lock_does_not_block_and_idle_clock_unloads() -> None:
    at = [0.0]
    unloaded: list[bool] = []
    lease = GpuLease({"reranker": lambda: unloaded.append(True)}, clock=lambda: at[0])
    ready, finish = Event(), Event()

    def hold() -> None:
        with lease.lock:
            ready.set()
            finish.wait(1)

    thread = Thread(target=hold)
    thread.start()
    ready.wait(1)
    try:
        with lease.search_use() as available:
            assert not available
    finally:
        finish.set()
        thread.join()
    with lease.search_use() as available:
        assert available
    at[0] = 599
    lease.expire_idle()
    assert not unloaded
    at[0] = 600
    lease.expire_idle()
    assert unloaded == [True] and lease.owner is None


def test_compound_grams_and_fts_escaping(store: Store) -> None:
    with store.batch() as conn:
        add_mail(conn, 1, body="배전반절연저항 측정 결과와 일정 검토 내용을 공유합니다.")
    fake = FakeEmbedding()
    run_index(indexer(store, fake)[0])
    service = SearchService(fake)
    result = service.search(store.writer, '절연저항 " OR *', mode="keyword", rewrite=False, rerank=False)
    assert result["mail_ids"] == [1]
    assert "grams" in result["items"][0]["matched_fields"]
    # 리랭커를 꺼 둔 것(None)은 생략으로 표시하지 않는다.
    assert "reranker" not in service.search(store.writer, "절연저항", rewrite=False)["skipped"]


def test_reranker_failure_keeps_original_ranking(store: Store) -> None:
    fake = populated(store)

    class Broken(FakeReranker):
        def score(self, query: str, documents: Sequence[str]) -> list[float]:
            raise ValueError("secret question")

    service = SearchService(fake, reranker=Broken())
    before = service.search(store.writer, "예산", mode="keyword", rewrite=False, rerank=False)
    after = service.search(store.writer, "예산", mode="keyword", rewrite=False)
    assert before["mail_ids"] == after["mail_ids"]
    assert after["skipped"]["reranker"] == "리랭커 생략: 실행 실패"


def test_sender_expansion_includes_mail_outside_initial_keyword_limit(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = populated(store)
    with store.batch() as conn:
        conn.execute("UPDATE mail SET sender_address='a@test' WHERE id=2")
        conn.execute("UPDATE mail SET subject='예산 예산 예산 예산 예산' WHERE id=1")
    run_index(indexer(store, fake)[0])
    from mailmgr.features.search.service import chunk_text

    chunk = store.writer.execute(
        "SELECT id FROM index_chunk WHERE owner_kind='mail' AND owner_key='1'"
    ).fetchone()[0]
    vector = fake.encode_documents([chunk_text(store.writer, chunk, count_tokens=fake.count_tokens)])[0]
    monkeypatch.setattr(fake, "encode_query", lambda _: vector)
    service = SearchService(fake, tuning=replace(TUNING, candidates=1))
    result = service.search(store.writer, "예산", mode="hybrid", rewrite=False, rerank=False)
    assert result["mail_ids"] == [1, 2]


def test_pagination_and_mail_limit_after_thread_folding(store: Store) -> None:
    with store.batch() as conn:
        for mid in range(1, 27):
            add_mail(conn, mid, body="예산 프로젝트 검토와 일정 조정 사항을 길게 공유합니다.")
    fake = FakeEmbedding()
    run_index(indexer(store, fake)[0])
    service = SearchService(fake)
    first = service.search(store.writer, "예산", mode="keyword", rewrite=False, rerank=False)
    second = service.search(store.writer, "예산", mode="keyword", rewrite=False, rerank=False, page=2)
    assert len(first["items"]) == 20 and first["has_more"]
    assert len(second["items"]) == 6 and not second["has_more"]
    assert {r["mail_id"] for r in first["items"]}.isdisjoint(r["mail_id"] for r in second["items"])
    assert set(first["timings"]) >= {"rewrite", "keyword", "vector", "reranker", "total"}


def test_unknown_dates_are_excluded_even_with_only_end_filter(store: Store) -> None:
    fake = populated(store)
    with store.batch() as conn:
        conn.execute("UPDATE mail SET received_at=NULL,sent_at=NULL WHERE id=1")
    result = SearchService(fake).search(
        store.writer, "예산", mode="keyword", rewrite=False, rerank=False, filters={"to": "2026-12-31"}
    )
    assert result["mail_ids"] == [2]


def test_empty_index_does_not_load_embedding(store: Store) -> None:
    fake = FakeEmbedding()
    result = SearchService(fake).search(store.writer, "예산", rewrite=False, rerank=False)
    assert result["items"] == [] and fake.calls == []


def test_keyword_attachment_hit_has_filename_and_chunk_location(store: Store) -> None:
    fake = populated(store)
    with store.batch() as conn:
        add_attachment(conn, 1, name="검토.txt")
        conn.execute("UPDATE attachment_text SET text_md='첨부전용단어를 포함하는 자세한 검토 결과 문서'")
    run_index(indexer(store, fake)[0])
    result = SearchService(fake).search(
        store.writer, "첨부전용단어", mode="keyword", rewrite=False, rerank=False
    )
    assert result["mail_ids"] == [1]
    assert result["items"][0]["attachments"] == ["검토.txt"]
    assert result["items"][0]["location"]["owner_kind"] == "attachment"


@pytest.mark.parametrize("external", [False, True])
def test_request_source_cache_matches_uncached_and_invalidates_changes(
    store: Store, monkeypatch: pytest.MonkeyPatch, external: bool
) -> None:
    from mailmgr.features.search import service as module

    fake = populated(store)
    chunks = store.writer.execute("SELECT id FROM index_chunk WHERE owner_kind='mail'").fetchall()
    cache = module.ChunkTextCache()
    calls = []
    original = module._mail_source
    search_conn = store.reader() if external else store.writer

    def counted(*args: object, **kwargs: object) -> object:
        calls.append(True)
        return original(*args, **kwargs)  # type: ignore[arg-type]

    expected = module.chunk_text(search_conn, chunks[0][0], count_tokens=fake.count_tokens)
    monkeypatch.setattr(module, "_mail_source", counted)
    for _ in range(2):
        assert (
            module.chunk_text(search_conn, chunks[0][0], count_tokens=fake.count_tokens, cache=cache)
            == expected
        )
    assert len(calls) == 1
    with store.batch() as conn:
        conn.execute("UPDATE mail_body SET new_body_md='원천 변경' WHERE mail_id=1")
    with pytest.raises(module.StaleChunk):
        module.chunk_text(search_conn, chunks[0][0], count_tokens=fake.count_tokens, cache=cache)
    if external:
        search_conn.close()


def test_search_without_attachments_uses_only_subject_and_body(store: Store) -> None:
    fake = populated(store)
    with store.batch() as conn:
        add_attachment(conn, 1, name="검토.txt")
        conn.execute("UPDATE attachment_text SET text_md='첨부전용단어와 배전반절연저항 측정 결과 문서'")
    run_index(indexer(store, fake)[0])
    service = SearchService(fake)
    for query in ("첨부전용단어", "절연저항"):
        hit = service.search(store.writer, query, mode="keyword", rewrite=False, rerank=False)
        assert hit["mail_ids"] == [1]
        miss = service.search(
            store.writer, query, mode="keyword", rewrite=False, rerank=False, attachments=False
        )
        assert miss["mail_ids"] == []
    chunk = store.writer.execute("SELECT id FROM index_chunk WHERE owner_kind='attachment'").fetchone()[0]
    from mailmgr.features.search.service import chunk_text

    text = chunk_text(store.writer, chunk, count_tokens=fake.count_tokens)
    with_files = service.search(store.writer, text, mode="vector", rewrite=False, rerank=False)
    assert with_files["items"][0]["location"]["owner_kind"] == "attachment"
    body_only = service.search(
        store.writer, text, mode="vector", rewrite=False, rerank=False, attachments=False
    )
    assert body_only["items"] and all(
        item["location"] is None or item["location"]["owner_kind"] == "mail" for item in body_only["items"]
    )
