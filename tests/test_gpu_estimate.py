"""가짜 GPU 메모리와 가짜 Ollama 응답으로 GPU 필요량 추정 규칙을 검증한다."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from mailmgr.app import gpu
from mailmgr.app.assembly import open_store
from mailmgr.core.jobs import GpuLease
from mailmgr.core.jobs.gpu import GpuInterrupted, GpuMemory
from mailmgr.core.store import Store

GB = gpu.GB


class FakeOllama:
    def __init__(self) -> None:
        self.tags: list[dict[str, Any]] = []
        self.loaded: list[dict[str, Any]] = []

    def __call__(self, url: str, path: str) -> list[dict[str, Any]]:
        return self.tags if path == "tags" else self.loaded


@pytest.fixture
def ollama(monkeypatch: pytest.MonkeyPatch) -> FakeOllama:
    fake = FakeOllama()
    monkeypatch.setattr(gpu, "ollama_models", fake)
    monkeypatch.setattr(gpu, "gpu_total_gb", lambda: 8.0)
    # 화면 표시 등 다른 프로그램이 0.8GB를 쓰는 8GB GPU(빈 GPU)
    monkeypatch.setattr(gpu, "gpu_memory", lambda: (7.2, 0.0))
    return fake


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    with closing(open_store(tmp_path)) as opened:
        yield opened


def test_estimate_from_file_size_is_capped_at_gpu_capacity_minus_one(
    store: Store, ollama: FakeOllama
) -> None:
    ollama.tags = [
        {"name": "big", "size": int(6.13 * GB)},
        {"name": "small", "size": 2 * GB},
        {"name": "huge", "size": 40 * GB},
    ]
    assert gpu.required_gb(store.writer, "small", total_gb=8.0) == pytest.approx(2.4)
    assert gpu.required_gb(store.writer, "big", total_gb=8.0) == pytest.approx(7.0)  # 7.36을 자름
    assert gpu.required_gb(store.writer, "huge", total_gb=8.0) == pytest.approx(7.0)
    assert gpu.required_gb(store.writer, "big", total_gb=24.0) == pytest.approx(7.356, abs=0.01)
    assert gpu.required_gb(store.writer, "big", total_gb=None) == pytest.approx(7.356, abs=0.01)


def test_user_and_measured_values_are_never_capped(store: Store, ollama: FakeOllama) -> None:
    ollama.tags = [{"name": "big", "size": 20 * GB}]
    with store.batch() as conn:
        conn.execute("INSERT INTO setting VALUES ('gpu.measured_gb.big','7.5')")
    assert gpu.required_gb(store.writer, "big", total_gb=8.0) == 7.5
    with store.batch() as conn:
        conn.execute("INSERT INTO setting VALUES ('gpu.required_gb.big','7.9')")
    assert gpu.required_gb(store.writer, "big", total_gb=8.0) == 7.9


def test_model_larger_than_gpu_starts_on_empty_gpu_with_desktop_usage(
    tmp_path: Path, store: Store, ollama: FakeOllama
) -> None:
    ollama.tags = [{"name": "big", "size": int(6.13 * GB)}]
    memory = gpu.GpuMonitor(tmp_path, lambda _: "big").check("ollama", "big")
    assert memory is not None
    assert memory.required_gb + 1 <= memory.available_gb  # 수정 전에는 7.36+1 > 7.2로 30분 대기
    with store.batch() as conn:
        conn.execute("INSERT INTO setting VALUES ('gpu.required_gb.big','7.5')")
    pinned = gpu.GpuMonitor(tmp_path, lambda _: "big").check("ollama", "big")
    assert pinned is not None and pinned.required_gb == 7.5  # 직접 넣은 값은 그대로 기다린다.
    assert pinned.required_gb + 1 > pinned.available_gb


def test_capped_estimate_does_not_wait_when_others_only_use_display_memory(
    tmp_path: Path, store: Store, ollama: FakeOllama, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 8GB GPU에서 다른 프로그램(화면 표시)이 0.94GB를 쓰고, 파일 추정(1.2배)이 7.4GB인 모델
    ollama.tags = [{"name": "big", "size": int(7.4 / 1.2 * GB)}]
    monkeypatch.setattr(gpu, "gpu_memory", lambda: (8.0 - 0.94, 0.0))
    memory = gpu.GpuMonitor(tmp_path, lambda _: "big").check("ollama", "big")
    assert memory is not None and memory.required_gb < 7.0
    lease = GpuLease(
        {"ollama": lambda: None},
        checker=lambda *_: memory,
        wait=lambda _: pytest.fail("대기하면 안 된다"),
    )
    lease.acquire("ollama", "big")
    assert lease.owner == "ollama"


def test_near_capacity_estimate_does_not_wait_on_empty_gpu(
    tmp_path: Path, store: Store, ollama: FakeOllama, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 파일 추정 6.9GB는 자르는 기준(7GB) 아래지만 여유 1GB를 더하면 빈 8GB GPU(6.84GB)를 넘는다.
    ollama.tags = [{"name": "vision", "size": int(6.9 / 1.2 * GB)}]
    monkeypatch.setattr(gpu, "gpu_memory", lambda: (6.84, 0.0))
    memory = gpu.GpuMonitor(tmp_path, lambda _: "vision").check("ollama", "vision")
    assert memory is not None and memory.enough
    monkeypatch.setattr(gpu, "gpu_memory", lambda: (4.0, 0.0))
    busy = gpu.GpuMonitor(tmp_path, lambda _: "vision").check("ollama", "vision")
    assert busy is not None and not busy.enough  # 다른 프로그램이 GPU를 쓰면 기다린다.


def test_capped_estimate_waits_and_ends_gpu_busy_when_another_program_uses_gpu(
    tmp_path: Path, store: Store, ollama: FakeOllama, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 다른 프로그램이 4GB를 쓰는 8GB GPU: 자른 추정(전체−1GB=7GB)을 그대로 써서 기다린다.
    ollama.tags = [{"name": "big", "size": int(7.4 / 1.2 * GB)}]
    monkeypatch.setattr(gpu, "gpu_memory", lambda: (4.0, 0.0))
    monitor = gpu.GpuMonitor(tmp_path, lambda _: "big")
    memory = monitor.check("ollama", "big")
    assert memory == GpuMemory(7.0, 4.0)
    now = [0.0]
    lease = GpuLease(
        {"ollama": lambda: None},
        checker=monitor.check,
        clock=lambda: now[0],
        wait=lambda seconds: now.__setitem__(0, now[0] + seconds),
    )
    lease.configure_wait(timeout=600, stop_requested=lambda: False)
    with pytest.raises(GpuInterrupted) as stopped:
        lease.acquire("ollama", "big")
    assert stopped.value.reason == "gpu_busy" and lease.owner is None


def test_small_model_still_waits_when_gpu_is_occupied(
    tmp_path: Path, store: Store, ollama: FakeOllama, monkeypatch: pytest.MonkeyPatch
) -> None:
    ollama.tags = [{"name": "small", "size": 2 * GB}]
    monkeypatch.setattr(gpu, "gpu_memory", lambda: (1.0, 0.0))
    memory = gpu.GpuMonitor(tmp_path, lambda _: "small").check("ollama", "small")
    assert memory is not None and memory.required_gb == pytest.approx(2.4) and memory.available_gb == 1.0


def measured(store: Store, key: str) -> float | None:
    row = store.writer.execute(
        "SELECT value FROM setting WHERE key=?", (gpu.MEASURED_PREFIX + key,)
    ).fetchone()
    return None if row is None else float(json.loads(row[0]))


def test_remember_ignores_partially_loaded_model(store: Store, ollama: FakeOllama) -> None:
    ollama.tags = [{"name": "gemma:e4b", "size": int(6.13 * GB)}]
    # 일부(파일의 절반 미만)만 GPU에 올라간 순간
    ollama.loaded = [{"name": "gemma:e4b", "size": int(7 * GB), "size_vram": int(2.0 * GB)}]
    with store.batch() as conn:
        gpu.remember_ollama(conn, "gemma:e4b")
    assert measured(store, "gemma:e4b") is None
    # 전부 올라간 뒤의 값은 기억한다.
    ollama.loaded = [{"name": "gemma:e4b", "size": int(7 * GB), "size_vram": int(4.7 * GB)}]
    with store.batch() as conn:
        gpu.remember_ollama(conn, "gemma:e4b")
    assert measured(store, "gemma:e4b") == pytest.approx(4.7)
    # 이미 기억한 값은 다시 일부만 올라간 값으로 덮이지 않는다.
    ollama.loaded = [{"name": "gemma:e4b", "size": int(7 * GB), "size_vram": int(1.0 * GB)}]
    with store.batch() as conn:
        gpu.remember_ollama(conn, "gemma:e4b")
    assert measured(store, "gemma:e4b") == pytest.approx(4.7)


def test_remember_ignores_ollama_040_underreport_and_unknown_file_size(
    store: Store, ollama: FakeOllama
) -> None:
    # Ollama 0.40: gemma4:e4b가 GPU를 약 4.7GB 쓰는데 size·size_vram을 모두 0.33GB로 보고한다.
    reported = int(0.33 * GB)
    ollama.tags = [{"name": "gemma4:e4b", "size": int(6.13 * GB)}]
    ollama.loaded = [{"name": "gemma4:e4b", "size": reported, "size_vram": reported}]
    with store.batch() as conn:
        gpu.remember_ollama(conn, "gemma4:e4b")
    assert measured(store, "gemma4:e4b") is None
    # 파일 크기를 모르면 적재 크기(같이 작게 보고됨)로 확인할 수 없으므로 기억하지 않는다.
    ollama.tags = []
    with store.batch() as conn:
        gpu.remember_ollama(conn, "gemma4:e4b")
    assert measured(store, "gemma4:e4b") is None
    ollama.tags = [{"name": "other", "size": 8 * GB}]
    ollama.loaded = [{"name": "other", "size": 8 * GB, "size_vram": 4 * GB}]  # 정확히 절반은 기억한다.
    with store.batch() as conn:
        gpu.remember_ollama(conn, "other")
    assert measured(store, "other") == pytest.approx(4.0)


# --- Ollama 보고값을 믿지 않음: 이름으로만 판단하고 다른 Ollama 모델은 내린 뒤 다시 잰다 ---

GEMMA = "gemma4:e4b"
UNDERREPORT = int(0.33 * GB)  # Ollama 0.40이 gemma4:e4b(실제 약 4.7GB)에 대해 보고하는 크기


class FakeGpu:
    """빈 메모리는 nvidia-smi처럼 실제 사용량을 반영하고, Ollama 목록은 크기를 작게 보고한다."""

    def __init__(self, ollama: FakeOllama, monkeypatch: pytest.MonkeyPatch) -> None:
        self.ollama, self.unloads, self.unload_works = ollama, 0, True
        self.other_program_gb = 0.0
        ollama.tags = [{"name": GEMMA, "size": int(6.13 * GB)}, {"name": "qwen3:8b", "size": int(4.87 * GB)}]
        monkeypatch.setattr(gpu, "gpu_memory", lambda: (self.free(), 0.0))
        monkeypatch.setattr(gpu, "unload_all", self.unload_all)
        monkeypatch.setattr(gpu, "RECLAIM_SECONDS", 0.2)

    def load(self, name: str) -> None:
        self.ollama.loaded = [{"name": name, "size": UNDERREPORT, "size_vram": UNDERREPORT}]

    def free(self) -> float:
        # 화면 표시 0.8GB, 올라간 Ollama 모델마다 실제 4.7GB
        return 8.0 - 0.8 - 4.7 * len(self.ollama.loaded) - self.other_program_gb

    def unload_all(self, base_url: str) -> bool:
        self.unloads += 1
        if self.unload_works:
            self.ollama.loaded = []
        return self.unload_works


@pytest.fixture
def fake_gpu(ollama: FakeOllama, monkeypatch: pytest.MonkeyPatch) -> FakeGpu:
    return FakeGpu(ollama, monkeypatch)


def lease_for(monitor: gpu.GpuMonitor, now: list[float] | None = None) -> GpuLease:
    clock = now if now is not None else [0.0]

    def wait(seconds: float) -> None:
        if now is None:
            pytest.fail("기다리면 안 된다")
        clock[0] += seconds

    lease = GpuLease(
        {"ollama": lambda: None, "embedding": lambda: None, "reranker": lambda: None},
        checker=monitor.check,
        reclaim=monitor.reclaim,
        clock=lambda: clock[0],
        wait=wait,
    )
    lease.configure_wait(timeout=600, stop_requested=lambda: False)
    return lease


def test_same_ollama_model_already_loaded_starts_without_waiting_or_unloading(
    tmp_path: Path, store: Store, fake_gpu: FakeGpu
) -> None:
    fake_gpu.load(GEMMA)  # 서버 시작 때 연결 시험이 올려 둔 상태: 빈 메모리 약 2.5GB
    monitor = gpu.GpuMonitor(tmp_path, lambda _: None)
    memory = monitor.check("ollama", GEMMA)
    assert memory is not None and memory.model_loaded and memory.required_gb + 1 > memory.available_gb
    lease = lease_for(monitor)
    lease.acquire("ollama", GEMMA)
    assert lease.owner == "ollama" and fake_gpu.unloads == 0


@pytest.mark.parametrize(("user", "model"), [("embedding", None), ("ollama", GEMMA)])
def test_other_ollama_model_is_unloaded_then_memory_is_measured_again(
    tmp_path: Path, store: Store, fake_gpu: FakeGpu, user: str, model: str | None
) -> None:
    # 임베딩이 쓰려 할 때의 gemma4, 또는 gemma4가 쓰려 할 때의 다른 Ollama 모델
    fake_gpu.load(GEMMA if user == "embedding" else "qwen3:8b")
    monitor = gpu.GpuMonitor(tmp_path, lambda _: "nlpai-lab/KURE-v3")
    lease = lease_for(monitor)
    lease.acquire(user, model)  # type: ignore[arg-type]
    assert lease.owner == user and fake_gpu.unloads == 1 and fake_gpu.ollama.loaded == []


def test_query_paths_never_unload_ollama_models(tmp_path: Path, store: Store, fake_gpu: FakeGpu) -> None:
    fake_gpu.load("qwen3:8b")
    monitor = gpu.GpuMonitor(tmp_path, lambda user: "Qwen/Qwen3-Reranker-4B" if user == "reranker" else None)
    lease = lease_for(monitor)
    with lease.query_use(GEMMA) as available:
        assert available is False
    with lease.search_use() as available:
        assert available is False
    assert fake_gpu.unloads == 0 and lease.owner is None
    # 질의 경로도 이미 올라간 같은 모델이면 충분으로 본다.
    fake_gpu.load(GEMMA)
    with lease.query_use(GEMMA) as available:
        assert available is True
    assert fake_gpu.unloads == 0


def test_question_path_reclaims_other_ollama_model_only_without_build(
    tmp_path: Path, store: Store, fake_gpu: FakeGpu
) -> None:
    monitor = gpu.GpuMonitor(tmp_path, lambda _: "nlpai-lab/KURE-v3")
    lease = lease_for(monitor)
    lease.acquire("embedding")
    fake_gpu.load("qwen3:8b")
    unloads = fake_gpu.unloads
    # 빌드가 GPU를 쥐고 있으면 질문 실행도 내리지 않는다.
    with lease.query_use(GEMMA, reclaim=True) as available:
        assert available is False
    assert fake_gpu.unloads == unloads
    lease.release_background("embedding")
    with lease.query_use(GEMMA, reclaim=True) as available:
        assert available is True
    assert fake_gpu.unloads == unloads + 1 and fake_gpu.ollama.loaded == []


def test_other_program_using_gpu_still_waits_without_unloading(
    tmp_path: Path, store: Store, fake_gpu: FakeGpu
) -> None:
    fake_gpu.other_program_gb = 5.0  # Ollama 모델 없음, 다른 프로그램이 5GB
    monitor = gpu.GpuMonitor(tmp_path, lambda _: "nlpai-lab/KURE-v3")
    now = [0.0]
    lease = lease_for(monitor, now)
    with pytest.raises(GpuInterrupted) as stopped:
        lease.acquire("embedding")
    assert stopped.value.reason == "gpu_busy" and now[0] >= 600
    assert fake_gpu.unloads == 0 and lease.owner is None


def test_failed_unload_falls_back_to_waiting_and_retries_each_measurement(
    tmp_path: Path, store: Store, fake_gpu: FakeGpu
) -> None:
    fake_gpu.load(GEMMA)
    fake_gpu.unload_works = False
    monitor = gpu.GpuMonitor(tmp_path, lambda _: "nlpai-lab/KURE-v3")
    now = [0.0]
    lease = lease_for(monitor, now)
    lease.configure_wait(timeout=150, stop_requested=lambda: False)
    with pytest.raises(GpuInterrupted):
        lease.acquire("embedding")
    # 측정(0·60·120초, 끝 150초)마다 한 번씩 내리기를 다시 시도한다.
    assert fake_gpu.unloads == 4
