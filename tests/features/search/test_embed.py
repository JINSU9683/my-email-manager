"""캐시에 있는 실제 모델과 합성 데이터만 쓰는 선택 시험."""

from __future__ import annotations

import math
import os

import pytest
import sqlite_vec

from mailmgr.app.assembly import pin_embedding
from mailmgr.core.embedding import DIMENSION, LocalEmbedding
from mailmgr.core.jobs import GpuLease, JobRunner, JobState
from mailmgr.core.store import Store
from mailmgr.features.search.service import INDEX, IndexJob
from mailmgr.features.triage.service import current_state

from .conftest import add_mail

pytestmark = pytest.mark.skipif(os.environ.get("MAILMGR_TEST_EMBED") != "1", reason="실제 KURE-v3 선택 시험")

CARD_QUERY = "훈민정음은 언제 만들어졌나요?"
CARD_DOCS = [
    "세종대왕은 1443년에 훈민정음을 창제하고 1446년에 이를 반포하였다.",
    "김치는 배추나 무를 소금에 절인 뒤 고춧가루와 젓갈을 넣어 발효시킨 음식이다.",
    "한라산은 해발 1,947m로 남한에서 가장 높은 산이며 제주도 중앙에 자리한다.",
]


def test_embed_card_rank_and_synthetic_mail_knn(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    monkeypatch.setenv("HF_HUB_DISABLE_TELEMETRY", "1")
    model = LocalEmbedding()
    try:
        documents = model.encode_documents(CARD_DOCS)
        query = model.encode_query(CARD_QUERY)
        assert len(query) == DIMENSION and all(len(v) == DIMENSION for v in documents)
        assert all(abs(math.sqrt(sum(x * x for x in v)) - 1) < 0.001 for v in [query, *documents])
        scores = [sum(x * y for x, y in zip(query, v, strict=True)) for v in documents]
        assert sorted(range(3), key=lambda i: -scores[i]) == [0, 1, 2]
        assert model.count_tokens(CARD_DOCS[0]) > 0
        with store.batch() as c:
            for mid, body in enumerate(CARD_DOCS, 1):
                add_mail(c, mid, body=body)
        lease = GpuLease({"embedding": model.unload, "ollama": lambda: None})
        job = IndexJob(model, current_state, pin_embedding, lease, tokenize=lambda x: x)
        runner = JobRunner(store, {INDEX: job})
        jid = runner.submit(INDEX)
        assert runner.run(jid) == JobState.DONE, runner._load(jid)["error"]
        assert model._model is None and lease.owner is None
        chunks = store.writer.execute("SELECT id,text FROM index_chunk ORDER BY id").fetchall()
        assert len(chunks) == 3
        vectors = model.encode_documents([r["text"] for r in chunks])
        for row, vector in zip(chunks, vectors, strict=True):
            nearest = store.writer.execute(
                "SELECT chunk_id FROM chunk_vec WHERE embedding MATCH ? AND k=1 ORDER BY distance",
                (sqlite_vec.serialize_float32(vector),),
            ).fetchone()
            assert nearest[0] == row["id"]
    finally:
        model.unload()
