"""검색 포트는 변환 없이 하이브리드 검색하고 읽을 수 있는 근거만 반환한다."""

from typing import Any

from mailmgr.app.qa_read import QaReader
from mailmgr.app.qa_search import QaSearch
from mailmgr.core.store import Store
from mailmgr.features.qa.ports import QaSearchPort

from .conftest import add_file, add_mail


class FakeSearch:
    def __init__(self, items: list[dict[str, Any]], *, keyword_only: bool = False) -> None:
        self.items = items
        self.keyword_only = keyword_only
        self.kwargs: dict[str, Any] = {}

    def search(self, conn: object, question: str, **kwargs: Any) -> dict[str, Any]:
        self.kwargs = kwargs
        return {"items": self.items, "skipped": {"vector": "준비 중"} if self.keyword_only else {}}


def test_search_port_returns_passages_and_passes_filters(qa_store: Store) -> None:
    conn = qa_store.writer
    add_mail(conn, 1, body="이번 납기는 20일입니다.")
    add_file(conn, 1)
    fake = FakeSearch(
        [
            {
                "mail_id": 1,
                "location": {
                    "owner_kind": "attachment",
                    "owner_key": "a" * 64,
                    "part": "attachment_text",
                    "start": 0,
                    "end": 9,
                },
            }
        ],
        keyword_only=True,
    )
    read = QaReader(conn, qa_store.data_dir, qa_store.config)
    port: QaSearchPort = QaSearch(conn, fake, read)

    def cancel() -> None:
        pass

    result = port.search(
        "납기",
        date_from="2026-01-01",
        date_to="2026-11-14",
        mail_ids=frozenset({1}),
        in_attachments=False,
        ready_wait=15,
        check_cancel=cancel,
    )
    assert result.keyword_only and len(result.candidates) == 1
    passage = result.candidates[0]
    assert passage.row.mail_id == 1 and passage.owner_kind == "attachment"
    assert passage.blob_hash == "a" * 64 and passage.attachment_id is not None
    assert passage.text == "문서 전체 텍스트" and passage.part == "attachment_text"
    assert fake.kwargs["rewrite"] is False and fake.kwargs["mode"] == "hybrid"
    assert fake.kwargs["attachments"] is False and fake.kwargs["ready_wait"] == 15
    assert fake.kwargs["check_cancel"] is cancel
    assert "previous_rewrite" not in fake.kwargs
    assert fake.kwargs["filters"] == {"from": "2026-01-01", "to": "2026-11-14"}
    assert fake.kwargs["mail_ids"] == {1}


def test_search_filters_excluded_purged_and_unowned_files(qa_store: Store) -> None:
    conn = qa_store.writer
    add_mail(conn, 1)
    add_mail(conn, 2, state="excluded")
    add_file(conn, 2)
    fake = FakeSearch(
        [
            {"mail_id": 2},
            {"mail_id": 999},
            {
                "mail_id": 1,
                "location": {"owner_kind": "attachment", "owner_key": "a" * 64, "part": "attachment_text"},
            },
            {"mail_id": 1},
        ]
    )
    port = QaSearch(conn, fake, QaReader(conn, qa_store.data_dir, qa_store.config))
    result = port.search("질문")
    assert [c.row.mail_id for c in result.candidates] == [1]
    assert result.candidates[0].text == "새 본문 확인 부탁드립니다."
    assert not result.keyword_only


def test_search_includes_thread_matches_and_limits(qa_store: Store) -> None:
    conn = qa_store.writer
    for mid in range(1, 5):
        add_mail(conn, mid)
    fake = FakeSearch([{"mail_id": 1, "thread_matches": [{"mail_id": 2}, {"mail_id": 3}]}, {"mail_id": 4}])
    port = QaSearch(conn, fake, QaReader(conn, qa_store.data_dir, qa_store.config))
    assert [c.row.mail_id for c in port.search("질문", limit=3).candidates] == [1, 2, 3]


def test_search_preserves_identifier_ranks_across_thread_matches(qa_store: Store) -> None:
    conn = qa_store.writer
    for mid in range(1, 6):
        add_mail(conn, mid)
    fake = FakeSearch(
        [
            {
                "mail_id": 1,
                "exact_identifier_rank": 1,
                "thread_matches": [
                    {"mail_id": 3, "exact_identifier_rank": 3},
                    {"mail_id": 4},
                    {"mail_id": 5},
                ],
            },
            {"mail_id": 2, "exact_identifier_rank": 2},
        ]
    )
    port = QaSearch(conn, fake, QaReader(conn, qa_store.data_dir, qa_store.config))
    assert [c.row.mail_id for c in port.search("ABC123", limit=3).candidates] == [1, 2, 3]


def test_real_search_with_fake_model_reads_passages_and_rechecks_exclusion(qa_store: Store) -> None:
    from mailmgr.features.search.query import SearchService

    from ..search.conftest import FakeEmbedding, indexer, run_index

    conn = qa_store.writer
    add_mail(conn, 1, body="프로젝트 예산 검토 결과와 승인 일정을 확인하고 의견을 보내 주세요.")
    add_mail(conn, 2, body="다른 사업의 프로젝트 예산 검토 결과를 확인하고 의견을 보내 주세요.")
    fake = FakeEmbedding()
    run_index(indexer(qa_store, fake)[0])
    port = QaSearch(conn, SearchService(fake), QaReader(conn, qa_store.data_dir, qa_store.config))
    result = port.search("예산", limit=2)
    assert {c.row.mail_id for c in result.candidates} == {1, 2}
    assert all("예산" in c.text and c.part == "mail_body" for c in result.candidates)
    conn.execute("UPDATE triage_override SET state='excluded' WHERE mail_id=2")
    assert [c.row.mail_id for c in port.search("예산").candidates] == [1]


def test_grader_chunks_match_first_then_cosine_distance_or_source_order(qa_store: Store) -> None:
    import sqlite_vec

    from mailmgr.core.embedding import EmbeddingNotReady
    from mailmgr.features.search.query import SearchService

    from ..search.conftest import FakeEmbedding, indexer, run_index

    class Embedding(FakeEmbedding):
        down = False

        def encode_query(self, text: str) -> list[float]:
            if self.down:
                raise EmbeddingNotReady()
            return [1.0, 0.0] + [0.0] * 1022

    conn = qa_store.writer
    add_mail(conn, 1)
    for ordinal, key in enumerate(("a" * 64, "b" * 64)):
        conn.execute(
            "INSERT INTO attachment(mail_id,ordinal,filename,blob_hash,method) VALUES (1,?,?,?,'file')",
            (ordinal, f"file{ordinal}.pdf", key),
        )
        conn.execute(
            "INSERT INTO attachment_text(blob_hash,status,text_md,extractor,extractor_version,created_at)"
            " VALUES (?,'done',?,'text',1,'now')",
            (key, "문서 전체 텍스트" if ordinal == 0 else "두 번째 첨부 내용"),
        )
    conn.execute("INSERT INTO body_image VALUES (1,0,?,'cid')", ("c" * 64,))
    conn.execute(
        "INSERT INTO image_text(blob_hash,status,text_md,description,created_at)"
        " VALUES (?,'done','그림 속 합성 글자','그림 설명','now')",
        ("c" * 64,),
    )
    fake = Embedding()
    run_index(indexer(qa_store, fake)[0])
    strength = {"a": 1.0, "c": 0.8, "1": 0.6, "b": 0.1}
    for chunk_id, owner in conn.execute("SELECT id,owner_key FROM index_chunk"):
        x = strength[owner[0]]
        vector = sqlite_vec.serialize_float32([x, (1 - x * x) ** 0.5] + [0.0] * 1022)
        conn.execute("UPDATE chunk_vec SET embedding=? WHERE chunk_id=?", (vector, chunk_id))

    port = QaSearch(conn, SearchService(fake), QaReader(conn, qa_store.data_dir, qa_store.config))
    (hit,) = port.search("문서", evidence_chunks=3, in_attachments=True).candidates
    assert hit.text == "문서 전체 텍스트"
    assert [c.part for c in hit.other_chunks] == ["image_text", "mail_body"]
    assert hit.other_chunks[0].text == "그림 설명\n그림 속 합성 글자"
    assert [c.distance_rank for c in hit.other_chunks] == [1, 2]

    fake.down = True
    result = port.search("문서", evidence_chunks=3, in_attachments=True)
    assert result.keyword_only
    (hit,) = result.candidates
    assert hit.text == "문서 전체 텍스트"
    assert [c.part for c in hit.other_chunks] == ["mail_body", "attachment_text"]
    assert [c.distance_rank for c in hit.other_chunks] == [None, None]
    (body_only,) = port.search("본문", evidence_chunks=3, in_attachments=False).candidates
    assert body_only.part == "mail_body"
    assert body_only.other_chunks == ()
