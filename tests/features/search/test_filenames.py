"""첨부 이름 전용 색인(키워드·벡터)의 생성·갱신·검색 후보."""

from __future__ import annotations

import sqlite3
from dataclasses import replace

import pytest

from mailmgr.core.embedding import EmbeddingNotReady
from mailmgr.core.store import Store
from mailmgr.features.search.domain.filenames import (
    filename_key,
    filename_vector_text,
    name_chunks,
    spaced_name,
)
from mailmgr.features.search.domain.query import TUNING
from mailmgr.features.search.filenames import FilenameMatcher, keyword_filenames, nearest_filenames
from mailmgr.features.search.query import SearchService
from mailmgr.features.search.service import clear_index
from mailmgr.features.triage.service import set_override

from .conftest import FakeEmbedding, add_attachment, add_mail, indexer, run_index

NAME_PREFIX = "첨부 파일 이름: "


def attach(
    conn: sqlite3.Connection,
    mid: int,
    name: str,
    digest: str | None,
    *,
    ordinal: int = 1,
    inline: int = 0,
) -> None:
    conn.execute(
        "INSERT INTO attachment(mail_id,ordinal,filename,blob_hash,method,is_inline)"
        " VALUES (?,?,?,?,'file',?)",
        (mid, ordinal, name, digest, inline),
    )


def names(store: Store) -> dict[str, str]:
    return {r[0]: r[1] for r in store.writer.execute("SELECT name_key,name FROM filename_index")}


def name_texts(fake: FakeEmbedding) -> list[str]:
    return [text for call in fake.calls for text in call if text.startswith(NAME_PREFIX)]


def counts(store: Store) -> tuple[int, int]:
    conn = store.writer
    return (
        conn.execute("SELECT count(*) FROM filename_index").fetchone()[0],
        conn.execute("SELECT count(*) FROM filename_vec").fetchone()[0],
    )


def test_name_rules_normalize_key_and_vector_text() -> None:
    assert filename_key("  DR　회의록   V1.DOCX ") == "dr 회의록 v1.docx"
    assert filename_key("B샘플_DR.docx") == filename_key("b샘플_dr.DOCX")
    assert spaced_name("B샘플_DR_회의록_20260312.docx") == "B샘플 DR 회의록 20260312 docx"
    assert name_chunks("HPM-1200S_사양_v2_20260312.pdf") == ["HPM-1200S", "v2", "20260312", "pdf"]
    text = filename_vector_text("B샘플_DR_회의록_20260312.docx", lambda t: len(t.split()))
    assert text == "첨부 파일 이름: B샘플_DR_회의록_20260312.docx / B샘플 DR 회의록 20260312 docx"
    # 토큰 상한(64)에서 자른다.
    assert len(filename_vector_text("가 " * 200, lambda t: len(t.split())).split()) == 64


def test_migration_creates_filename_tables(store: Store) -> None:
    conn = store.writer
    columns = [r[1] for r in conn.execute("PRAGMA table_info(filename_index)")]
    assert columns == ["id", "name_key", "name", "input_hash", "embed_model", "indexed_at"]
    assert [r[1] for r in conn.execute("PRAGMA table_info(filename_fts)")] == ["words", "grams"]
    assert conn.execute("SELECT 1 FROM sqlite_master WHERE name='filename_vec'").fetchone()
    insert = (
        "INSERT INTO filename_index(name_key,name,input_hash,embed_model,indexed_at) VALUES (?,?,'h','m','t')"
    )
    conn.execute(insert, ("a", "a"))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(insert, ("a", "b"))


def test_index_syncs_target_names_add_update_delete(store: Store) -> None:
    with store.batch() as conn:
        add_mail(conn, 1)
        add_mail(conn, 2, "record_only")
        add_mail(conn, 3, "excluded")
        add_attachment(conn, 1, "a" * 64, "B샘플_DR_회의록_20260312.docx")
        attach(conn, 1, "image001.png", "e" * 64, ordinal=2, inline=1)  # 본문 이미지는 뺀다
        attach(conn, 2, "HPM-1200S 도면.zip", "b" * 64)  # 텍스트 없는 첨부도 이름은 색인한다
        attach(conn, 2, "회의록 사본.docx", "a" * 64, ordinal=2)  # 이름을 바꿔 다시 붙인 같은 파일
        attach(conn, 2, "b샘플_dr_회의록_20260312.DOCX", "a" * 64, ordinal=3)  # 같은 키, 뒤 메일
        attach(conn, 3, "비밀 계약.xlsx", "c" * 64)  # 제외 메일의 이름
    fake = FakeEmbedding()
    runner, _ = indexer(store, fake)
    run_index(runner)
    assert names(store) == {
        "b샘플_dr_회의록_20260312.docx": "B샘플_DR_회의록_20260312.docx",  # 가장 앞선 메일의 이름
        "hpm-1200s 도면.zip": "HPM-1200S 도면.zip",
        "회의록 사본.docx": "회의록 사본.docx",
    }
    assert counts(store) == (3, 3)
    assert sorted(name_texts(fake)) == sorted(
        filename_vector_text(n, fake.count_tokens) for n in names(store).values()
    )
    assert keyword_filenames(store.writer, "도면") == ["hpm-1200s 도면.zip"]
    assert keyword_filenames(store.writer, "HPM-1200S") == ["hpm-1200s 도면.zip"]
    assert keyword_filenames(store.writer, "20260312") == ["b샘플_dr_회의록_20260312.docx"]
    assert set(keyword_filenames(store.writer, "회의록")) == {
        "b샘플_dr_회의록_20260312.docx",
        "회의록 사본.docx",
    }
    assert keyword_filenames(store.writer, "비밀") == []

    # 바뀐 것이 없으면 다시 임베딩하지 않는다.
    before = len(fake.calls)
    run_index(runner)
    assert len(fake.calls) == before

    # 이름을 바꾸면 새 이름만 임베딩하고 사라진 이름은 지운다.
    with store.batch() as conn:
        conn.execute("UPDATE attachment SET filename='회의록 최종.docx' WHERE filename='회의록 사본.docx'")
    named = len(name_texts(fake))
    run_index(runner)
    assert name_texts(fake)[named:] == [filename_vector_text("회의록 최종.docx", fake.count_tokens)]
    assert "회의록 사본.docx" not in names(store) and "회의록 최종.docx" in names(store)
    assert keyword_filenames(store.writer, "사본") == []
    assert counts(store) == (3, 3)

    # 메일이 제외되면 그 메일에만 있던 이름을 지운다.
    with store.batch() as conn:
        set_override(conn, 2, "excluded")
    run_index(runner)
    assert names(store) == {"b샘플_dr_회의록_20260312.docx": "B샘플_DR_회의록_20260312.docx"}
    assert counts(store) == (1, 1)
    assert keyword_filenames(store.writer, "도면") == []

    with store.batch() as conn:
        clear_index(conn)
    assert counts(store) == (0, 0)
    assert (
        store.writer.execute("SELECT count(*) FROM filename_fts WHERE filename_fts MATCH 'docx'").fetchone()[
            0
        ]
        == 0
    )


def test_filename_vector_finds_nearest_name(store: Store) -> None:
    with store.batch() as conn:
        add_mail(conn, 1)
        attach(conn, 1, "HPM-1200S 도면.zip", "b" * 64)
        attach(conn, 1, "견적서.pdf", "c" * 64, ordinal=2)
    fake = FakeEmbedding()
    run_index(indexer(store, fake)[0])
    query = filename_vector_text("견적서.pdf", fake.count_tokens)
    found = nearest_filenames(store.writer, fake.encode_query(query), limit=2)
    assert found[0][0] == "견적서.pdf" and found[0][1] == pytest.approx(0, abs=1e-5)
    assert FilenameMatcher(store.writer, fake).similar(query, limit=1) == ["견적서.pdf"]

    class NotReady(FakeEmbedding):
        def encode_query(self, text: str) -> list[float]:
            raise EmbeddingNotReady("준비 중")

    assert FilenameMatcher(store.writer, NotReady()).similar(query) == []
    assert FilenameMatcher(store.writer, None).similar(query) == []


def name_only(store: Store) -> FakeEmbedding:
    """첨부 이름이 메일 키워드에 들어가지 않는 첨부(파일 해시 없음)로 이름 목록만 맞게 한다."""
    with store.batch() as conn:
        add_mail(conn, 1, body="예산 검토 결과를 공유합니다. 다음 주까지 의견을 보내 주세요.")
        add_mail(conn, 2, body="지난 회의 자료를 보냅니다. 장비 배치를 확인해 주세요.")
        add_mail(conn, 3, "excluded", body="지난 회의 자료를 보냅니다. 장비 배치를 확인해 주세요.")
        attach(conn, 2, "HPM-1200S 도면.zip", None)
        attach(conn, 3, "HPM-1200S 도면.zip", None)
    fake = FakeEmbedding()
    run_index(indexer(store, fake)[0])
    return fake


def test_filename_keyword_candidates_join_search_only_with_attachments(store: Store) -> None:
    fake = name_only(store)
    service = SearchService(fake, tuning=replace(TUNING, filename_factor=0.5))

    def search(service: SearchService, **kwargs: object) -> dict[str, object]:
        return service.search(store.writer, "도면", mode="keyword", rewrite=False, rerank=False, **kwargs)  # type: ignore[arg-type]

    result = search(service)
    assert result["mail_ids"] == [2]  # 제외 메일은 이름이 같아도 빠진다
    assert result["items"][0]["attachments"] == ["HPM-1200S 도면.zip"]  # type: ignore[index]
    assert search(service, attachments=False)["mail_ids"] == []
    assert search(SearchService(fake, tuning=replace(TUNING, filename_factor=0)))["mail_ids"] == []
    # 날짜 필터 같은 요청 조건도 다른 후보와 같이 건다.
    assert search(service, filters={"from": "2030-01-01"})["mail_ids"] == []


def test_filename_vector_candidates_raise_owner_and_factor_zero_keeps_ranking(store: Store) -> None:
    fake = name_only(store)
    query = filename_vector_text("HPM-1200S 도면.zip", fake.count_tokens)

    def search(tuning: object = TUNING, **kwargs: object) -> dict[str, object]:
        service = SearchService(fake, tuning=tuning)  # type: ignore[arg-type]
        return service.search(store.writer, query, mode="vector", rewrite=False, rerank=False, **kwargs)  # type: ignore[arg-type]

    off = search()  # 기본 계수 0
    plain = search(attachments=False)
    on = search(replace(TUNING, filename_factor=0.5))
    # 계수 0은 이름 목록을 전혀 쓰지 않는다(첨부를 끈 검색과 순위·점수가 같다).
    assert off["mail_ids"] == plain["mail_ids"]
    assert [i["score"] for i in off["items"]] == [i["score"] for i in plain["items"]]  # type: ignore[union-attr]
    scores = {i["mail_id"]: i["score"] for i in on["items"]}  # type: ignore[union-attr]
    off_scores = {i["mail_id"]: i["score"] for i in off["items"]}  # type: ignore[union-attr]
    assert scores[2] == pytest.approx(off_scores[2] + TUNING.vector_weight * 0.5 / (TUNING.rrf_k + 1))
    assert scores[1] == pytest.approx(off_scores[1])
    item = next(i for i in on["items"] if i["mail_id"] == 2)  # type: ignore[union-attr]
    assert "HPM-1200S 도면.zip" in item["attachments"]


def test_filename_lists_follow_semantic_unavailability(store: Store) -> None:
    fake = name_only(store)

    class NotReady(FakeEmbedding):
        def encode_query(self, text: str) -> list[float]:
            raise EmbeddingNotReady("준비 중")

    result = SearchService(NotReady(), tuning=replace(TUNING, filename_factor=0.5)).search(
        store.writer, "도면", rewrite=False, rerank=False
    )
    assert result["skipped"]["vector"]  # type: ignore[index]
    assert result["mail_ids"] == [2]
    assert fake.calls  # 색인은 원래 임베딩으로 만들었다
