"""웹 먹통 진단 스크립트(scripts/diag_web_hang.py)의 화면 흉내가 지금 서버와 맞는지 본다."""

from __future__ import annotations

import importlib.util
import sys
import threading
import time
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from mailmgr.app.config import Settings
from mailmgr.app.server import create_app

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "diag_web_hang.py"


@pytest.fixture(scope="module")
def diag() -> ModuleType:
    spec = importlib.util.spec_from_file_location("diag_web_hang", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclass가 모듈을 이름으로 찾는다
    spec.loader.exec_module(module)
    return module


def test_settings_paths_exist(diag: ModuleType, tmp_path: Path) -> None:
    app = create_app(Settings(data_dir=tmp_path / "data"))
    known = {path for path, calls in app.openapi()["paths"].items() if "get" in calls}
    listed = {path for paths in diag.SETTINGS_TABS.values() for path in paths}
    assert listed - known == set()


def scenario(diag: ModuleType, monkeypatch: pytest.MonkeyPatch, seconds: float, answers: dict[str, Any]):
    """요청을 보내지 않고 (경로, 보낸 시각)만 적는다. 쉬는 시간은 1/100로 줄인다."""
    asked: list[tuple[str, float]] = []
    lock = threading.Lock()
    began = time.monotonic()

    def fetch_json(base: str, path: str, timeout: float) -> tuple[float, Any]:
        with lock:
            asked.append((path, time.monotonic() - began))
        return 1.0, answers.get(path)

    monkeypatch.setattr(diag, "fetch_json", fetch_json)
    run = diag.Scenario("http://test", began + seconds, None)
    monkeypatch.setattr(run, "pause", lambda wait: time.sleep(min(wait / 100, 0.05)))
    return run, asked


def test_settings_tab_opens_every_sub_tab(diag: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    run, asked = scenario(diag, monkeypatch, 1.0, {})
    run.settings_tab()
    paths = {path for path, _ in asked}
    assert paths == {path for tab in diag.SETTINGS_TABS.values() for path in tab}


@pytest.mark.parametrize(
    ("stale", "state", "again"),
    [(True, "done", True), (False, "done", False), (True, "running", False)],
)
def test_sources_are_read_again_only_while_idle_and_recounting(
    diag: ModuleType, monkeypatch: pytest.MonkeyPatch, stale: bool, state: str, again: bool
) -> None:
    monkeypatch.setattr(diag, "RECOUNT_SECONDS", 0.1)
    run, asked = scenario(
        diag,
        monkeypatch,
        1.0,
        {
            "/api/sources": {"interpretation_stale": stale},
            "/api/builds/current": {"items": [{"id": 1, "state": state, "steps": []}]},
        },
    )
    run.build_tab()
    assert (sum(path == "/api/sources" for path, _ in asked) > 1) is again
