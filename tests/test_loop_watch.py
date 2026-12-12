"""이벤트 루프가 멈추면 막은 코드 위치를 서버 로그에 남기는지 확인한다."""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
import types
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from mailmgr.app import server
from mailmgr.app.build.worker import BuildWorker
from mailmgr.app.config import Settings
from mailmgr.app.log_formatter import SafeFormatter
from mailmgr.app.loop_watch import watch_loop
from mailmgr.app.search_runtime import SearchRuntime


def _app_function(source: str, name: str) -> Callable[..., Any]:
    """감시는 mailmgr 코드의 위치를 찾으므로, 그 이름을 가진 모듈의 함수로 만든다."""
    module = types.ModuleType("mailmgr.app.fake_route")
    module.__dict__["time"] = time
    exec(source, module.__dict__)  # noqa: S102 - 시험 안의 고정 코드
    function: Callable[..., Any] = module.__dict__[name]
    return function


blocking = _app_function("def blocking(seconds):\n    time.sleep(seconds)\n", "blocking")
working = _app_function(
    "def working(stop):\n    while not stop.is_set():\n        time.sleep(0.01)\n", "working"
)


def _stalls(caplog: pytest.LogCaptureFixture, place: str = "") -> list[Any]:
    """기록된 멈춤. 병렬 시험에서 PC가 바빠 생긴 다른 멈춤을 빼려면 막은 위치를 준다."""
    return [
        r
        for r in caplog.records
        if getattr(r, "safe_event", None) == "loop_stall" and r.category.startswith(place)  # type: ignore[attr-defined]
    ]


BLOCKING = "mailmgr.app.fake_route:blocking:2"


def _run(action: Callable[[], None], settle: float = 0.5) -> None:
    async def main() -> None:
        with watch_loop():
            await asyncio.sleep(0.25)
            action()
            await asyncio.sleep(settle)

    asyncio.run(main())


def test_stall_records_the_blocking_place(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING)
    _run(lambda: blocking(1.0))
    (record,) = _stalls(caplog, BLOCKING)
    assert record.seconds >= 0.5
    assert record.detail == "loop"


def test_stall_records_threads_working_at_the_time(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING)
    stop = threading.Event()
    thread = threading.Thread(target=working, args=(stop,))
    thread.start()
    try:
        _run(lambda: blocking(1.0))
    finally:
        stop.set()
        thread.join()
    (record,) = _stalls(caplog, BLOCKING)
    assert any(place.startswith("mailmgr.app.fake_route:working:") for place in record.threads)


@pytest.mark.timing
def test_short_delay_is_not_recorded(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING)
    _run(lambda: blocking(0.25))
    assert _stalls(caplog) == []


@pytest.mark.timing
def test_endless_stall_is_recorded_before_it_ends(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    caplog.set_level(logging.WARNING)
    monkeypatch.setattr("mailmgr.app.loop_watch.ONGOING_S", 0.6)
    _run(lambda: blocking(1.5))
    assert [r.detail for r in _stalls(caplog)] == ["ongoing", "loop"]


def test_log_line_has_places_only(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING)
    _run(lambda: blocking(0.8))
    (record,) = _stalls(caplog, BLOCKING)
    line = json.loads(SafeFormatter().format(record))
    assert set(line) == {"time", "level", "logger", "event", "seconds", "category", "detail", "threads"}
    assert line["event"] == "loop_stall"


def test_server_watches_its_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(SearchRuntime, "start_warmup", lambda self: None)
    monkeypatch.setattr(BuildWorker, "start", lambda self: None)
    settings = Settings(
        data_dir=tmp_path / "data", config_dir=tmp_path / "config", web_dist=tmp_path / "no-web"
    )
    app = server.create_app(settings)

    async def slow() -> dict[str, bool]:
        blocking(1.0)
        return {"ok": True}

    app.add_api_route("/slow", slow)
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        assert client.get("/api/ping").json() == {"ok": True}
        assert client.get("/slow").status_code == 200
        time.sleep(0.4)
    assert len(_stalls(caplog, BLOCKING)) == 1
    assert not [t for t in threading.enumerate() if t.name == "mailmgr-loop-watch"]
