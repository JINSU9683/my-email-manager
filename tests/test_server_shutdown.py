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


def test_shutdown_uses_server_exit_flag_without_signal(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """CLI가 띄운 서버는 신호 없이 끝낸다. SIGINT로 끝내면 종료 코드가 Ctrl+C가 되어 cmd가 묻는다."""
    import signal
    from types import SimpleNamespace

    raised: list[int] = []
    monkeypatch.setattr(signal, "raise_signal", raised.append)
    app = create_app(Settings(data_dir=tmp_path))
    app.state.server = SimpleNamespace(should_exit=False)
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        assert client.post("/api/server/shutdown").status_code == 200
    assert app.state.server.should_exit is True and raised == []


def test_serve_ctrl_c_exits_quietly(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    import uvicorn

    from mailmgr.app import cli

    def interrupted(self: uvicorn.Server, sockets: object = None) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(uvicorn.Server, "run", interrupted)
    cli.main(["serve", "--data-dir", str(tmp_path)])  # 예외 없이 끝난다(종료 코드 0)


def test_server_stops_even_if_asyncio_lost_count_of_a_closed_connection() -> None:
    """브라우저가 끊은 연결을 asyncio가 열린 것으로 세고 있어도 끝난다(Windows, WinError 10054)."""
    import socket
    import threading
    import time
    from collections.abc import AsyncIterator
    from contextlib import asynccontextmanager

    from fastapi import FastAPI

    from mailmgr.app import cli

    closed = threading.Event()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        yield
        closed.set()

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = cli._server(FastAPI(lifespan=lifespan), port)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    until = time.monotonic() + 15
    while not server.started and time.monotonic() < until:
        time.sleep(0.01)
    server.servers[0]._attach()  # type: ignore[attr-defined]
    server.should_exit = True
    thread.join(timeout=12)
    assert not thread.is_alive() and closed.is_set()  # 작업 스레드·DB를 닫는 정리도 거친다
