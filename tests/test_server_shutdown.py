"""serve.cmd가 다시 켜기 전에 부르는 서버 정상 종료 요청(초기 구축 설계 "서버 다시 켜기")."""

from __future__ import annotations

import os
from pathlib import Path

from fastapi.testclient import TestClient

from mailmgr.app.config import Settings
from mailmgr.app.server import create_app


def test_shutdown_request_stops_server_after_reply(tmp_path: Path) -> None:
    app = create_app(Settings(data_dir=tmp_path))
    calls: list[str] = []
    app.state.request_shutdown = lambda: calls.append("stop")
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        response = client.post("/api/server/shutdown")
        assert response.status_code == 200
        assert response.json() == {"pid": os.getpid()}
    assert calls == ["stop"]


def test_shutdown_request_keeps_local_only_checks(tmp_path: Path) -> None:
    app = create_app(Settings(data_dir=tmp_path))
    calls: list[str] = []
    app.state.request_shutdown = lambda: calls.append("stop")
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        # 다른 웹사이트가 브라우저를 통해 서버를 끄지 못한다.
        assert (
            client.post("/api/server/shutdown", headers={"Origin": "https://evil.example"}).status_code == 403
        )
        assert client.get("/api/server/shutdown").status_code >= 400
    assert calls == []
