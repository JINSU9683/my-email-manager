"""가짜 측정기로 GPU 대기·중단·재개를 검증한다. 실제 GPU는 별도 옵트인이다."""

from __future__ import annotations

import json
import os
from contextlib import closing
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from features.ingestion.test_waves import add_raw
from features.ingestion.test_waves import factory as wave_factory
from mailmgr.app import gpu
from mailmgr.app.assembly import open_store
from mailmgr.app.build.api import build_status
from mailmgr.app.build.worker import BuildWorker, enqueue
from mailmgr.app.config import Settings
from mailmgr.app.server import create_app
from mailmgr.core.jobs import BatchContext, BatchResult, GpuLease
from mailmgr.core.jobs.gpu import GpuMemory


def test_monitor_adds_process_memory_but_not_ollama_reports_and_remembers_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with closing(open_store(tmp_path)) as store:
        monkeypatch.setattr(gpu, "gpu_memory", lambda: (2.0, 1.0))
        monkeypatch.setattr(gpu, "gpu_total_gb", lambda: 8.0)
        monkeypatch.setattr(
            gpu,
            "ollama_models",
            lambda url, path: (
                [{"name": "fake", "size_vram": 3 * gpu.GB}]
                if path == "ps"
                else [{"name": "fake", "size": 2 * gpu.GB}]
            ),
        )
        monitor = gpu.GpuMonitor(tmp_path, lambda _: "fake")
        result = monitor.check("ollama", "fake")
        # Ollama의 size_vram은 더하지 않는다(빈 2GB + 이 프로세스 1GB). 같은 모델이 올라가 있다는 사실만 본다.
        assert result == GpuMemory(2.4, 3.0, model_loaded=True)
        with store.batch() as conn:
            gpu.remember_ollama(conn, "fake")
        assert monitor.check("ollama", "fake") == GpuMemory(3.0, 3.0, model_loaded=True)
        with store.batch() as conn:
            conn.execute("INSERT INTO setting VALUES ('gpu.required_gb.fake','4.5')")
            gpu.remember_ollama(conn, "fake")
        assert monitor.check("ollama", "fake") == GpuMemory(4.5, 3.0, model_loaded=True)
        # 임베딩이 쓰려 할 때 올라간 Ollama 모델은 회수할 수 있는 다른 모델이다.
        assert monitor.check("embedding", "kure") == GpuMemory(3.0, 3.0, reclaimable=True)
        monkeypatch.setattr(gpu, "gpu_memory", lambda: None)
        assert monitor.check("ollama", "fake") is None


@pytest.mark.parametrize("request_kind", ["hourly", "nightly", "sync"])
def test_gpu_busy_rolls_back_batch_and_regular_request_resumes_fixed_wave(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request_kind: str
) -> None:
    from mailmgr.app.build import worker as module

    monkeypatch.setitem(module.WAVE_SIZES, "initial", 3)
    with closing(open_store(tmp_path)) as store:
        for mid in range(1, 6):
            add_raw(store, mid)
        bid = enqueue(store, "initial")
        at = [0.0]
        lease = GpuLease(
            {"embedding": lambda: None},
            checker=lambda *_: GpuMemory(3, 2),
            clock=lambda: at[0],
            wait=lambda seconds: at.__setitem__(0, at[0] + seconds),
        )

        def factory(s: object, config: Settings) -> dict:
            jobs = wave_factory(store, config)
            index = jobs["search.index"]
            index.lease = lease

            class Guarded:
                kind = "search.index"

                def __init__(self) -> None:
                    self.lease = lease

                def run_batch(self, ctx: BatchContext, cursor: object) -> BatchResult:
                    ctx.conn.execute("INSERT OR REPLACE INTO setting VALUES ('test.partial','true')")
                    result = ctx.isolate("index", "x", lambda: index.run_batch(ctx, cursor))
                    assert result is not None
                    return result

                def finish(self) -> None:
                    index.finish()

            jobs["search.index"] = Guarded()
            return jobs

        worker = BuildWorker(Settings(data_dir=tmp_path), factory)
        worker.run_next(store)
        status = build_status(store, bid)
        assert (status["state"], status["pause_reason"]) == ("paused", "gpu_busy")
        assert store.writer.execute("SELECT 1 FROM setting WHERE key='test.partial'").fetchone() is None
        assert store.writer.execute("SELECT COUNT(*) FROM job_failure").fetchone()[0] == 0
        checkpoint = store.writer.execute(
            "SELECT c.cursor FROM job_checkpoint c JOIN build_step s ON s.job_id=c.job_id"
            " WHERE s.build_id=? AND s.kind='ingestion.normalize'",
            (bid,),
        ).fetchone()[0]
        add_raw(store, 6)
        assert enqueue(store, request_kind) == bid
        assert build_status(store, bid)["pause_reason"] is None
        lease.checker = lambda *_: GpuMemory(3, 4)
        while worker.run_next(store):
            pass
        same = store.writer.execute(
            "SELECT c.cursor FROM job_checkpoint c JOIN build_step s ON s.job_id=c.job_id"
            " WHERE s.build_id=? AND s.kind='ingestion.normalize' ORDER BY s.seq LIMIT 1",
            (bid,),
        ).fetchone()[0]
        assert json.loads(same)["mail_ids"] == json.loads(checkpoint)["mail_ids"] == [5, 4, 3]
        assert build_status(store, bid)["state"] == "done"
        assert "gpu_busy" in (tmp_path / "logs/run.log").read_text()


def test_gpu_wait_observes_pause_and_exposes_memory_status(tmp_path: Path) -> None:
    with closing(open_store(tmp_path)) as store:
        bid = enqueue(store, "rebuild_index", params={"model": "fake"})
        statuses = []

        def wait(seconds: float) -> None:
            statuses.append(worker.gpu_waiting(bid))
            worker.pause(bid)

        lease = GpuLease({"embedding": lambda: None}, checker=lambda *_: GpuMemory(3, 2), wait=wait)

        class Handler:
            kind = "search.index"

            def __init__(self) -> None:
                self.lease = lease

            def run_batch(self, ctx: BatchContext, cursor: object) -> BatchResult:
                lease.acquire("embedding")
                return BatchResult(None, 1, True)

        worker = BuildWorker(Settings(data_dir=tmp_path), lambda *_: {"search.index": Handler()})
        worker.run_next(store)
        assert statuses[0]["required_gb"] == 4 and statuses[0]["available_gb"] == 2
        assert statuses[0]["started_at"].endswith("Z")
        status = build_status(store, bid)
        assert status["state"] == "paused" and status["pause_reason"] == "user"
        assert worker.gpu_waiting(bid) is None


def test_gpu_settings_api_validates_and_persists(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gpu, "ollama_models", lambda *_: [])
    with TestClient(create_app(Settings(data_dir=tmp_path)), base_url="http://127.0.0.1:8765") as client:
        assert client.post("/api/settings/gpu", json={"model": "fake", "required_gb": -1}).status_code == 422
        assert client.post("/api/settings/gpu", json={"model": "fake", "required_gb": 2.5}).status_code == 200
        assert {"model": "fake", "required_gb": 2.5} in client.get("/api/settings/gpu").json()["items"]


@pytest.mark.skipif(os.environ.get("MAILMGR_TEST_GPU") != "1", reason="실제 GPU 메타데이터 옵트인")
def test_live_gpu_memory_metadata() -> None:
    value = gpu.gpu_memory()
    assert value is None or (value[0] >= 0 and value[1] >= 0)


def test_gpu_settings_lists_only_models_on_this_pc(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """2026-11-26 e2e: 사내·외부 API·CLI 모델까지 "필요 GB" 빈 칸으로 보였다.

    GPU를 쓰는 로컬 모델만 보인다.
    """
    from dataclasses import replace

    from mailmgr.core.config import default_config_store
    from mailmgr.core.llm import DataClass, Endpoint, EndpointKind, load_stage, save_endpoint, save_stage

    monkeypatch.setattr(gpu, "ollama_models", lambda *_: [])
    config = default_config_store()
    save_endpoint(
        config, Endpoint("company", EndpointKind.OPENAI, "http://10.0.0.1/v1", frozenset(DataClass))
    )
    save_stage(config, replace(load_stage(config, "triage"), endpoint="company", model="remote-model"))
    with TestClient(create_app(Settings(data_dir=tmp_path)), base_url="http://127.0.0.1:8765") as client:
        models = {item["model"] for item in client.get("/api/settings/gpu").json()["items"]}
    assert "remote-model" not in models
    assert "nlpai-lab/KURE-v3" in models
