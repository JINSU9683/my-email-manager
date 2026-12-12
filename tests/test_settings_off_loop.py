"""설정 화면이 부르는 API가 이벤트 루프에서 설정 파일·DB를 읽지 않는지 확인한다.

회사 PC에서 설정 화면을 열 때마다 서버 전체가 0.6~0.8초 멈췄다(2026-12-12 진단). 시간은 PC마다 달라
시험으로 잡히지 않으므로, 루프 스레드에서 읽었는지를 직접 본다.
"""

from __future__ import annotations

import asyncio
import traceback
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from mailmgr.app import server
from mailmgr.app.build import api as build_api
from mailmgr.app.build.scheduler import TaskScheduler
from mailmgr.app.build.worker import BuildWorker
from mailmgr.app.config import Settings
from mailmgr.app.search_runtime import SearchRuntime
from mailmgr.core.config.store import ConfigStore
from mailmgr.core.store import Store


class LoopReads:
    """이벤트 루프가 도는 스레드에서 일어난 설정 파일·DB 접근의 호출 위치."""

    def __init__(self) -> None:
        self.on = False
        self.found: list[str] = []

    def check(self, what: str) -> None:
        if not self.on:
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        frame = next(f for f in reversed(traceback.extract_stack()) if f.filename != __file__)
        self.found.append(f"{what} ({Path(frame.filename).name}:{frame.name})")


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> LoopReads:
    reads = LoopReads()
    for name in ("_stamp", "locked"):
        real = getattr(ConfigStore, name)

        def watched(self: ConfigStore, *args: Any, _real: Any = real, _name: str = name) -> Any:
            reads.check(f"설정 파일 {_name}")
            return _real(self, *args)

        monkeypatch.setattr(ConfigStore, name, watched)
    writer = Store.writer.fget
    assert writer is not None

    def watched_writer(self: Store) -> Any:
        reads.check("DB")
        return writer(self)

    monkeypatch.setattr(Store, "writer", property(watched_writer))
    return reads


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reads: LoopReads) -> Iterator[TestClient]:
    monkeypatch.setattr(SearchRuntime, "start_warmup", lambda self: None)
    monkeypatch.setattr(BuildWorker, "start", lambda self: None)
    monkeypatch.setattr(TaskScheduler, "status", lambda self: [])
    monkeypatch.setattr(build_api, "_gpu_settings_items", lambda data_dir, names: [])
    settings = Settings(
        data_dir=tmp_path / "data", config_dir=tmp_path / "config", web_dist=tmp_path / "no-web"
    )
    with TestClient(server.create_app(settings), base_url="http://127.0.0.1:8765") as client:
        reads.on = True
        yield client
        reads.on = False


@pytest.mark.parametrize(
    "path",
    [
        "/api/setup",
        "/api/embedding/download",
        "/api/llm/endpoints",
        "/api/llm/endpoints/ollama/key",
        "/api/settings/office",
        "/api/settings/gpu",
        "/api/settings/interpretation-window",
        "/api/settings/interpretation-schedule",
        "/api/settings/interpretation-parallel",
        "/api/settings/start-date",
        "/api/settings/profile",
        "/api/sources/scan",
        "/api/schedule",
        "/api/reset",
        "/api/sources",
        "/api/builds/current",
    ],
)
def test_settings_reads_run_off_the_event_loop(client: TestClient, reads: LoopReads, path: str) -> None:
    response = client.get(path)
    assert response.status_code == 200, response.text
    assert reads.found == []


WINDOW = {"start": "20:00", "end": "06:00"}


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/api/settings/office", {"enabled": True}),
        ("/api/settings/interpretation-window", WINDOW),
        ("/api/settings/interpretation-schedule", {"weekday": WINDOW, "weekend": WINDOW}),
        ("/api/settings/interpretation-parallel", {"parallel": 2}),
        ("/api/settings/start-date", {"date": "2026-01-01"}),
        (
            "/api/llm/endpoints",
            {"name": "lan", "kind": "openai", "base_url": "http://127.0.0.1:9/v1", "models": ["m"]},
        ),
    ],
)
def test_settings_saves_run_off_the_event_loop(
    client: TestClient, reads: LoopReads, path: str, body: dict[str, Any]
) -> None:
    response = client.post(path, json=body)
    assert response.status_code == 200, response.text
    assert reads.found == []


def test_endpoint_delete_runs_off_the_event_loop(client: TestClient, reads: LoopReads) -> None:
    body = {"name": "lan", "kind": "openai", "base_url": "http://127.0.0.1:9/v1", "models": []}
    assert client.post("/api/llm/endpoints", json=body).status_code == 200
    reads.found.clear()
    assert client.delete("/api/llm/endpoints/lan").status_code == 200
    assert reads.found == []
