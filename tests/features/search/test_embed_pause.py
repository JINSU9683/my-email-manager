"""임베딩을 작은 묶음으로 나눠 묶음 사이에서 멈춤 요청을 확인하는지 가짜 임베딩으로 검증한다."""

from __future__ import annotations

import threading
import time
from collections.abc import Sequence
from pathlib import Path

import pytest

from mailmgr.app.assembly import MIGRATIONS
from mailmgr.core.jobs import JobState
from mailmgr.core.store import Store
from mailmgr.features.search.service import INDEX

from .conftest import FakeEmbedding, add_mail, indexer

MAILS = 20


class SlowEmbedding(FakeEmbedding):
    """글 하나마다 시간이 걸리는 임베딩(실제 GPU 묶음 1초를 줄인 값)."""

    def __init__(self, seconds: float) -> None:
        super().__init__()
        self.seconds = seconds

    def encode_documents(self, texts: Sequence[str]) -> list[list[float]]:
        time.sleep(self.seconds * len(texts))
        return super().encode_documents(texts)


def fill(store: Store) -> None:
    with store.batch() as conn:
        for mid in range(1, MAILS + 1):
            add_mail(conn, mid, body=f"{mid}번 프로젝트 예산 검토 결과를 공유합니다. 일정을 확인해 주세요.")


def snapshot(store: Store) -> list[tuple[object, ...]]:
    return [
        tuple(row)
        for row in store.writer.execute(
            "SELECT c.owner_kind, c.owner_key, c.seq, c.start, c.end, c.token_count, v.embedding"
            " FROM index_chunk c JOIN chunk_vec v ON v.chunk_id=c.id ORDER BY 1,2,3"
        )
    ]


@pytest.mark.timing
def test_pause_request_stops_within_one_embedding_slice_and_resume_matches_uninterrupted_run(
    store: Store, tmp_path: Path
) -> None:
    reference = Store(tmp_path / "reference")
    try:
        reference.migrate(MIGRATIONS)
        fill(reference)
        run_reference, _ = indexer(reference, FakeEmbedding(), batch_size=MAILS, embed_slice=1)
        assert run_reference.run(run_reference.submit(INDEX)) == JobState.DONE
        expected = snapshot(reference)
    finally:
        reference.close()
    assert len(expected) == MAILS

    fill(store)
    slow = SlowEmbedding(0.1)
    runner, job = indexer(store, slow, batch_size=MAILS, embed_slice=1)
    stop = threading.Event()
    job.lease.configure_wait(timeout=60, stop_requested=stop.is_set)
    requested_at: list[float] = []

    def request() -> None:
        time.sleep(0.35)
        requested_at.append(time.monotonic())
        stop.set()

    jid = runner.submit(INDEX)
    thread = threading.Thread(target=request)
    thread.start()
    state = runner.run(jid, stop_requested=stop.is_set)
    finished = time.monotonic()
    thread.join()
    assert state == JobState.PAUSED
    # 묶음 하나(0.1초)가 끝나면 멈춘다. 전체 20묶음(2초)을 기다리지 않는다.
    assert finished - requested_at[0] < 0.6
    assert 1 <= len(slow.calls) < MAILS
    # 멈춘 묶음의 결과는 쓰지 않는다.
    assert snapshot(store) == []

    stop.clear()
    resumed = slow.calls.copy()
    assert runner.run(jid, stop_requested=stop.is_set) == JobState.DONE
    assert snapshot(store) == expected
    # 재개는 멈춘 묶음부터 다시 하므로 앞서 임베딩한 글도 다시 계산한다.
    assert len(slow.calls) == len(resumed) + MAILS


def test_unconfigured_lease_never_interrupts_embedding(store: Store) -> None:
    fill(store)
    fake = FakeEmbedding()
    runner, _ = indexer(store, fake, batch_size=MAILS, embed_slice=7)
    assert runner.run(runner.submit(INDEX)) == JobState.DONE
    assert [len(call) for call in fake.calls] == [7, 7, 6]


class SlowLoadingEmbedding(FakeEmbedding):
    """재시작 직후처럼 토크나이저·가중치 불러오기가 수 초 걸리고 끊을 수 없는 임베딩."""

    def __init__(self, tokenizer_seconds: float, weight_seconds: float) -> None:
        super().__init__()
        self.tokenizer_seconds, self.weight_seconds = tokenizer_seconds, weight_seconds
        self.tokenizer_loads = self.weight_loads = 0
        self.tokenizer_ready, self.weights_ready = threading.Event(), threading.Event()
        self._load_lock = threading.Lock()  # 실제 ml_load_lock처럼 불러오기를 직렬화한다.

    def preload(self, *, weights: bool = False) -> None:
        with self._load_lock:
            if not self.tokenizer_ready.is_set():
                self.tokenizer_loads += 1
                time.sleep(self.tokenizer_seconds)
                self.tokenizer_ready.set()
            if weights and not self.weights_ready.is_set():
                self.weight_loads += 1
                time.sleep(self.weight_seconds)
                self.weights_ready.set()

    def count_tokens(self, text: str) -> int:
        assert self.tokenizer_ready.is_set(), "토크나이저를 불러오기 전에 토큰을 셌다"
        return super().count_tokens(text)

    def encode_documents(self, texts: Sequence[str]) -> list[list[float]]:
        assert self.weights_ready.is_set(), "가중치를 불러오기 전에 임베딩했다"
        return super().encode_documents(texts)


# 시험용 짧은 기준: 불러오기(2초)를 기다리지 않고 멈춰야 한다(실제 기준 5초).
STOP_LIMIT_SECONDS = 1.0


@pytest.mark.timing
@pytest.mark.parametrize("phase", ["tokenizer", "weights"])
def test_pause_during_model_loading_stops_quickly_and_resume_reuses_loaded_model(
    store: Store, phase: str
) -> None:
    fill(store)
    slow = SlowLoadingEmbedding(
        tokenizer_seconds=2.0 if phase == "tokenizer" else 0.0,
        weight_seconds=2.0 if phase == "weights" else 0.0,
    )
    runner, job = indexer(store, slow, batch_size=MAILS, embed_slice=4)
    stop = threading.Event()
    job.lease.configure_wait(timeout=60, stop_requested=stop.is_set)
    requested_at: list[float] = []

    def request() -> None:
        time.sleep(0.3)
        requested_at.append(time.monotonic())
        stop.set()

    jid = runner.submit(INDEX)
    thread = threading.Thread(target=request)
    thread.start()
    state = runner.run(jid, stop_requested=stop.is_set)
    finished = time.monotonic()
    thread.join()
    assert state == JobState.PAUSED
    assert finished - requested_at[0] < STOP_LIMIT_SECONDS
    assert slow.calls == [] and snapshot(store) == []

    # 보조 스레드는 불러오기를 끝까지 하고, 재개는 다시 불러오지 않는다.
    ready = slow.tokenizer_ready if phase == "tokenizer" else slow.weights_ready
    assert ready.wait(5)
    stop.clear()
    assert runner.run(jid, stop_requested=stop.is_set) == JobState.DONE
    assert slow.tokenizer_loads == 1 and slow.weight_loads == 1
    assert len(snapshot(store)) == MAILS


def test_resume_while_loading_waits_for_the_same_load(store: Store) -> None:
    fill(store)
    slow = SlowLoadingEmbedding(tokenizer_seconds=0.0, weight_seconds=1.0)
    runner, job = indexer(store, slow, batch_size=MAILS, embed_slice=4)
    stop = threading.Event()
    job.lease.configure_wait(timeout=60, stop_requested=stop.is_set)
    threading.Timer(0.2, stop.set).start()
    jid = runner.submit(INDEX)
    assert runner.run(jid, stop_requested=stop.is_set) == JobState.PAUSED
    stop.clear()
    # 불러오기가 끝나기 전에 재개해도 같은 불러오기를 기다릴 뿐 두 번 하지 않는다.
    assert not slow.weights_ready.is_set()
    assert runner.run(jid, stop_requested=stop.is_set) == JobState.DONE
    assert slow.weight_loads == 1 and len(snapshot(store)) == MAILS


class QueryCopyEmbedding(FakeEmbedding):
    """검색용 CPU 사본 불러오기를 기록하는 가짜 임베딩."""

    def __init__(self) -> None:
        super().__init__()
        self.order: list[str] = []

    def preload_query(self) -> None:
        self.order.append("query")

    def encode_documents(self, texts: Sequence[str]) -> list[list[float]]:
        self.order.append("documents")
        return super().encode_documents(texts)


def test_index_start_preloads_query_copy_before_embedding(store: Store) -> None:
    # 색인이 GPU 모델을 쓰는 동안 검색은 CPU 사본을 쓴다. 첫 검색이 사본 불러오기를 기다리지 않게
    # 색인을 시작할 때(임베딩 전에) 한 번 불러 둔다.
    fill(store)
    embedding = QueryCopyEmbedding()
    runner, _ = indexer(store, embedding, batch_size=4, embed_slice=4)
    assert runner.run(runner.submit(INDEX)) == JobState.DONE
    assert embedding.order[0] == "query" and embedding.order.count("query") == 1
    assert "documents" in embedding.order
