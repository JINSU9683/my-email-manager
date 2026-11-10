from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from mailmgr.app.config import Settings
from mailmgr.app.server import create_app


def test_office_setting_counts_and_environment_without_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mailmgr.app import assembly
    from mailmgr.app.build import api, env

    available = {"word": True, "excel": False, "powerpoint": True}
    monkeypatch.setattr(assembly, "installed", lambda: available)
    monkeypatch.setattr(api, "office_installed", lambda: available)
    monkeypatch.setattr(env, "office_installed", lambda: available)
    monkeypatch.setattr(env, "gpu_info", lambda: [])
    monkeypatch.setattr(env, "ollama_status", lambda _: {"running": True, "missing": []})
    monkeypatch.setattr(env, "outlook_installed", lambda: False)
    monkeypatch.setattr(env, "outlook_running", lambda: False)
    settings = Settings(data_dir=tmp_path, web_dist=tmp_path / "no-web")
    with TestClient(create_app(settings), base_url="http://127.0.0.1:8765") as client:
        assert client.get("/api/settings/office").json()["enabled"] is True
        assert client.post("/api/settings/office", json={"enabled": False}).status_code == 200
        assert client.get("/api/settings/office").json()["enabled"] is False
        assert client.get("/api/settings/office").json()["available"] == available
        assert client.get("/api/sources").json()["office_pending"] == 0
        checks = {item["name"]: item["status"] for item in client.get("/api/setup/env").json()["items"]}
        assert checks["Word"] == checks["PowerPoint"] == "ok"
        assert checks["Excel"] == "warning"
