"""캐시에 있는 실제 모델과 합성 데이터만 쓰는 선택 시험."""

from __future__ import annotations

import math
import os
from collections.abc import Sequence
from itertools import pairwise

import pytest
import sqlite_vec

from mailmgr.app.assembly import pin_embedding
from mailmgr.core.embedding import DIMENSION, LocalEmbedding
from mailmgr.core.jobs import GpuLease, JobRunner, JobState
from mailmgr.core.store import Store
from mailmgr.features.search.service import INDEX, IndexJob, chunk_text
from mailmgr.features.triage.service import current_state

from .conftest import add_attachment, add_mail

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
        chunks = store.writer.execute("SELECT id FROM index_chunk ORDER BY id").fetchall()
        assert len(chunks) == 3
        texts = [chunk_text(store.writer, r["id"]) for r in chunks]
        assert model._model is None  # 미리보기는 토크나이저만 쓰며 GPU 모델을 올리지 않는다.
        assert texts == [chunk_text(store.writer, r["id"], count_tokens=model.count_tokens) for r in chunks]
        vectors = model.encode_documents(texts)
        for row, vector in zip(chunks, vectors, strict=True):
            nearest = store.writer.execute(
                "SELECT chunk_id FROM chunk_vec WHERE embedding MATCH ? AND k=1 ORDER BY distance",
                (sqlite_vec.serialize_float32(vector),),
            ).fetchone()
            assert nearest[0] == row["id"]
    finally:
        model.unload()


def test_real_kure_attachment_limit_and_mail_overlap_match_embedded_text(store: Store) -> None:
    class RecordingEmbedding(LocalEmbedding):
        def __init__(self) -> None:
            super().__init__()
            self.texts: list[str] = []

        def encode_documents(self, texts: Sequence[str]) -> list[list[float]]:
            self.texts.extend(texts)
            return super().encode_documents(texts)

    model = RecordingEmbedding()
    body = "예산 " * 2600 + "메일끝단어"
    attachment = "견적 " * 2400 + "첨부제외단어"
    try:
        assert model.count_tokens(body) > 2000
        assert model.count_tokens(attachment) > 2000
        with store.batch() as c:
            add_mail(c, 1, body=body)
            add_attachment(c, 1)
            c.execute("UPDATE attachment_text SET text_md=?", (attachment,))
        lease = GpuLease({"embedding": model.unload, "ollama": lambda: None})
        job = IndexJob(model, current_state, pin_embedding, lease)
        runner = JobRunner(store, {INDEX: job})
        jid = runner.submit(INDEX)
        assert runner.run(jid) == JobState.DONE, runner._load(jid)["error"]
        rows = store.writer.execute("SELECT * FROM index_chunk ORDER BY id").fetchall()
        # 첨부 파일 이름 전용 색인의 벡터 글은 index_chunk가 아니라 따로 저장된다.
        chunk_texts = [t for t in model.texts if not t.startswith("첨부 파일 이름:")]
        assert [chunk_text(store.writer, r["id"]) for r in rows] == chunk_texts
        assert model._model is None
        mails = [r for r in rows if r["owner_kind"] == "mail"]
        files = [r for r in rows if r["owner_kind"] == "attachment"]
        assert len(files) == 4
        for previous, current in pairwise(mails):
            assert model.count_tokens(body[current["start"] : previous["end"]]) == 50
        for row in rows:
            source = body if row["owner_kind"] == "mail" else attachment
            assert model.count_tokens(source[row["start"] : row["end"]]) <= 500
        assert model.count_tokens(attachment[: files[-1]["end"]]) <= 2000
        assert "첨부제외단어" not in "\n".join(model.texts)
        assert "메일끝단어" in "\n".join(model.texts)
    finally:
        model.unload()
