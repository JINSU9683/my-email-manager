"""가져오기 시작일보다 이른 메일은 검색 결과에서 빠진다(검색 설계 "② 필터 · 기간 밖 메일")."""

from __future__ import annotations

from mailmgr.core.store import Store
from mailmgr.features.search.query import SearchService

from .conftest import FakeEmbedding, add_mail, indexer, run_index

CUTOFF = "2025-01-01T00:00:00Z"


def _dated(store: Store) -> None:
    with store.batch() as conn:
        for mid in (1, 2, 3):
            add_mail(conn, mid)
        conn.execute("UPDATE mail SET received_at='2024-06-01T00:00:00Z' WHERE id=1")
        conn.execute(
            "UPDATE mail SET sent_at='2025-03-01T00:00:00Z' WHERE id=2"
        )  # 받은 시각 없으면 보낸 시각
        # 3은 받은·보낸 시각이 모두 없다


def test_mails_before_start_or_undated_are_hidden(store: Store) -> None:
    _dated(store)
    fake = FakeEmbedding()
    run_index(indexer(store, fake)[0])
    everything = SearchService(fake).search(store.writer, "예산", rewrite=False)
    assert {item["mail_id"] for item in everything["items"]} == {1, 2, 3}
    limited = SearchService(fake, cutoff=lambda: CUTOFF).search(store.writer, "예산", rewrite=False)
    assert {item["mail_id"] for item in limited["items"]} == {2}
