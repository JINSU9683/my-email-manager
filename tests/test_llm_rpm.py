"""합성 저장소·가짜 모델만 쓰는 연결 RPM API와 작업 중단 시험."""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from core.test_llm_rate_limit import Clock, Factory
from mailmgr.app import server
from mailmgr.app.assembly import open_store
from mailmgr.app.build.api import stage_progress
from mailmgr.app.build.worker import BuildWorker, enqueue
from mailmgr.app.config import Settings
from mailmgr.core.config import ConfigStore, default_config_store
from mailmgr.core.jobs import BatchContext, BatchResult, OutsideWork
from mailmgr.core.jobs.wait import rate_waits
from mailmgr.core.llm import DataClass, LlmGateway, MemoryCredentialStore, load_endpoint, save_endpoint
from mailmgr.core.llm.rate_limit import RateLimiter


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setattr(server.SearchRuntime, "start_warmup", lambda _: None)
    monkeypatch.setattr(BuildWorker, "run_next", lambda *_: False)
    with TestClient(
        server.create_app(Settings(data_dir=tmp_path)), base_url="http://127.0.0.1:8765"
    ) as client:
        yield client


def test_rpm_save_read_clear_and_yaml_round_trip(client: TestClient) -> None:
    body = dict(name="rpm-test", base_url="https://llm.example.invalid/v1", rpm=5)
    assert client.post("/api/llm/endpoints", json=body).status_code == 200
    endpoint = next(ep for ep in client.get("/api/llm/endpoints").json()["items"] if ep["name"] == "rpm-test")
    assert endpoint["rpm"] == 5
    config = default_config_store()
    assert "rpm: 5" in config.path("settings.yaml").read_text(encoding="utf-8")
    assert load_endpoint(ConfigStore(config.config_dir), "rpm-test").rpm == 5
    assert client.post("/api/llm/endpoints", json={**body, "rpm": None}).status_code == 200
    assert load_endpoint(config, "rpm-test").rpm is None
    body.pop("rpm")
    assert client.post("/api/llm/endpoints", json=body).status_code == 200
    assert load_endpoint(config, "rpm-test").rpm is None


@pytest.mark.parametrize("rpm", [0, -1, 10001, 1.5, True, "5", ""])
@pytest.mark.parametrize(
    "path", ["/api/llm/endpoints", "/api/llm/endpoints/test", "/api/llm/endpoints/discover"]
)
def test_rpm_api_rejects_bad_values_with_field_and_reason(client: TestClient, path: str, rpm: object) -> None:
    result = client.post(
        path, json=dict(name="bad-rpm", base_url="https://llm.example.invalid/v1", model="fake", rpm=rpm)
    )
    assert result.status_code == 422
    error = result.json()["detail"][0]
    assert error["loc"][-1] == "rpm" and error["msg"]


def test_yaml_rejects_bad_rpm_and_preserves_last_good(client: TestClient) -> None:
    config = default_config_store()
    save_endpoint(config, replace(load_endpoint(config, "ollama"), rpm=5))
    assert load_endpoint(config, "ollama").rpm == 5
    path = config.path("settings.yaml")
    path.write_text(path.read_text(encoding="utf-8").replace("rpm: 5", "rpm: 0"), encoding="utf-8")
    assert load_endpoint(config, "ollama").rpm == 5
    assert any("rpm" in error.message for error in config.errors())
    assert (
        client.post(
            "/api/llm/endpoints", json=dict(name="blocked", base_url="https://llm.example.invalid/v1", rpm=2)
        ).status_code
        == 409
    )


@pytest.mark.parametrize("saved", [True, False])
def test_model_discovery_and_three_model_trials_obey_two_rpm(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, saved: bool
) -> None:
    import mailmgr.app.build.api as api

    clock = Clock()
    factory = Factory(clock)
    calls: list[float] = []

    def listing(*_: object) -> list[str]:
        calls.append(clock.now)
        return ["fake-a", "fake-b", "fake-c"]

    gw = LlmGateway(MemoryCredentialStore(), tmp_path, factory, listing, rate_limiter=clock.limiter())
    monkeypatch.setattr(api, "gateway", lambda _: gw)
    # 키를 넣은 저장 전 시험도 같은 limiter와 폼 rpm을 보존해야 한다.
    body = dict(name="trial", base_url="https://llm.example.invalid/v1", rpm=2, test_id="three-models")
    if saved:
        assert client.post("/api/llm/endpoints", json=body).status_code == 200
        discover_path = "/api/llm/endpoints/trial/discover"
        test_path = "/api/llm/endpoints/trial/test"
    else:
        body["api_key"] = "synthetic-key"
        discover_path = "/api/llm/endpoints/discover"
        test_path = "/api/llm/endpoints/test"
    models = client.post(discover_path, json=body).json()["models"]
    for model in models:
        assert client.post(test_path, json={**body, "model": model}).json()["ok"]
    stamps = sorted(calls + factory.sent)
    assert len(stamps) == 4 and stamps[-1] == 60
    assert all(sum(end - 60 < stamp <= end for stamp in stamps) <= 2 for end in stamps)
    assert client.get("/api/llm/tests/three-models").json()["wait_seconds"] is None
    if not saved:
        assert all(ep["name"] != "trial" for ep in client.get("/api/llm/endpoints").json()["items"])


@pytest.mark.timing
def test_trial_wait_status_and_stop_prevent_pending_or_later_send(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import mailmgr.app.build.api as api

    factory = Factory(Clock())
    gw = LlmGateway(MemoryCredentialStore(), tmp_path, factory, rate_limiter=RateLimiter())
    monkeypatch.setattr(api, "gateway", lambda _: gw)
    body = dict(
        name="trial", base_url="https://llm.example.invalid/v1", model="fake-a", rpm=1, test_id="stop-trial"
    )
    assert client.post("/api/llm/endpoints/test", json=body).json()["ok"]
    result: list[dict] = []

    def second() -> None:
        result.append(client.post("/api/llm/endpoints/test", json={**body, "model": "fake-b"}).json())

    thread = threading.Thread(target=second)
    thread.start()
    until = time.monotonic() + 2
    while time.monotonic() < until:
        status = client.get("/api/llm/tests/stop-trial").json()
        if status["wait_seconds"] is not None:
            break
        time.sleep(0.01)
    assert 55 <= status["wait_seconds"] <= 60
    tick = time.monotonic()
    assert client.delete("/api/llm/tests/stop-trial").status_code == 200
    assert time.monotonic() - tick < 0.5
    thread.join(0.5)
    assert not thread.is_alive() and result and not result[0]["ok"]
    assert "중지" in result[0]["detail"]
    assert not client.post("/api/llm/endpoints/test", json={**body, "model": "fake-c"}).json()["ok"]
    assert len(factory.sent) == 1
    assert client.get("/api/llm/tests/stop-trial").json() == {"wait_seconds": None, "stopped": True}


@pytest.mark.slow
@pytest.mark.timing
def test_background_build_wait_progress_pause_response_and_actual_stop(tmp_path: Path) -> None:
    settings = Settings(data_dir=tmp_path)
    config = default_config_store()
    save_endpoint(config, replace(load_endpoint(config, "ollama"), rpm=1))
    factory = Factory(Clock())
    gw = LlmGateway(MemoryCredentialStore(), tmp_path, factory, rate_limiter=RateLimiter())
    assert gw.test_endpoint(load_endpoint(config, "ollama"), "fake")[0]
    outside = OutsideWork()

    class Handler:
        kind = "triage.classify"

        def run_batch(self, ctx: BatchContext, cursor: object) -> BatchResult:
            with outside.attempt():
                call = gw.prepare("triage", [], DataClass.PUBLIC)
                outside.get("call", call.run_detached).save(ctx.conn)
                return BatchResult(1, 1, True)

    with closing(open_store(tmp_path)) as store:
        bid = enqueue(store, "sync", steps=[("triage.classify", {})])
        assert bid is not None
        worker = BuildWorker(settings, lambda *_: {"triage.classify": Handler()})

        def work() -> None:
            with closing(open_store(tmp_path)) as owner_store:
                assert worker.run_next(owner_store)

        thread = threading.Thread(target=work)
        thread.start()
        until = time.monotonic() + 2
        while not rate_waits(tmp_path) and time.monotonic() < until:
            time.sleep(0.01)
        waits = rate_waits(tmp_path)
        assert waits
        stage = next(s for s in stage_progress(store.writer, bid, waits) if s["kind"] == "triage.classify")
        assert stage["state"] == "running" and 55 <= stage["rate_wait_seconds"] <= 60
        tick = time.monotonic()
        worker.pause(bid)
        assert time.monotonic() - tick < 0.5
        thread.join(5)
        assert not thread.is_alive() and time.monotonic() - tick < 5
        assert store.writer.execute("SELECT state FROM build WHERE id=?", (bid,)).fetchone()[0] == "paused"
        assert store.writer.execute("SELECT COUNT(*) FROM job_failure").fetchone()[0] == 0
        assert len(factory.sent) == 1 and rate_waits(tmp_path) == {}
