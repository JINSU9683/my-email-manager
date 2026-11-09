from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from mailmgr.app.assembly import open_store
from mailmgr.app.config import Settings
from mailmgr.app.server import create_app
from mailmgr.core.jobs import RunLock


def test_cli_requests_matching_local_server_without_taking_its_lock(tmp_path: Path) -> None:
    from mailmgr.app.build.run_cli import request_server, run_once

    paths: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        post_status = 200

        def do_GET(self) -> None:
            body = json.dumps({"data_dir": str(tmp_path)}).encode()
            self.send_response(200)
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:
            paths.append(self.path)
            self.send_response(self.post_status)
            self.end_headers()
            self.wfile.write(b'{"id":1}')

        def log_message(self, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        with RunLock(tmp_path):
            assert run_once(Settings(data_dir=tmp_path, port=server.server_port), "sync") == 0
        assert paths == ["/api/runs/sync"]
        assert not (tmp_path / "mail.db").exists()
        assert request_server(Settings(data_dir=tmp_path / "other", port=server.server_port), "sync") is False
        assert paths == ["/api/runs/sync"]
        Handler.post_status = 403
        assert run_once(Settings(data_dir=tmp_path, port=server.server_port), "sync") == 1
        assert not (tmp_path / "mail.db").exists()
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_run_cli_delegates_or_runs_with_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from mailmgr.app.build import run_cli

    settings = Settings(data_dir=tmp_path)
    worker = Mock()
    monkeypatch.setattr(run_cli, "BuildWorker", lambda _: worker)
    monkeypatch.setattr(run_cli, "request_server", lambda *_: True)
    assert run_cli.run_once(settings, "hourly") == 0
    worker.run_next.assert_not_called()
    monkeypatch.setattr(run_cli, "request_server", lambda *_: False)
    with RunLock(tmp_path):
        assert run_cli.run_once(settings, "hourly") == 0
    worker.run_next.assert_not_called()
    monkeypatch.undo()
    from mailmgr.app.build import run_cli as real

    monkeypatch.setattr(real, "request_server", lambda *_: False)
    monkeypatch.setattr(
        real,
        "enqueue",
        lambda store, kind: __import__("mailmgr.app.build.worker", fromlist=["enqueue"]).enqueue(
            store, kind, steps=[]
        ),
    )
    assert real.run_once(settings, "hourly") == 0
    store = open_store(tmp_path)
    assert store.writer.execute("SELECT state FROM build").fetchone()[0] == "done"
    store.close()
    assert all(len(line.split()) == 4 for line in (tmp_path / "logs/run.log").read_text().splitlines())


def test_cli_data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from mailmgr.app import cli
    from mailmgr.app.build import run_cli

    received: list[tuple[Path, str]] = []
    monkeypatch.setattr(
        run_cli, "run_once", lambda settings, kind: received.append((settings.data_dir, kind)) or 0
    )
    cli.main(["run", "sync", "--data-dir", str(tmp_path)])
    assert received == [(tmp_path, "sync")]


def test_cli_startup_failure_records_only_safe_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mailmgr.app.build import run_cli

    def fail(_: Path) -> None:
        raise RuntimeError("메일 내용이나 키를 로그에 반사하지 않음")

    monkeypatch.setattr(run_cli, "request_server", lambda *_: False)
    monkeypatch.setattr(run_cli, "open_store", fail)
    assert run_cli.run_once(Settings(data_dir=tmp_path), "nightly") == 1
    assert (tmp_path / "logs/run.log").read_text().split()[1:] == ["nightly", "failed", "0"]


def test_schedule_runs_fallback_api_and_local_security(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mailmgr.app.build import api
    from mailmgr.app.build.worker import BuildWorker

    monkeypatch.setattr(api.TaskScheduler, "status", lambda _: [{"kind": "hourly", "registered": False}])
    monkeypatch.setattr(api.TaskScheduler, "register", lambda _, morning: [{"kind": "morning", "ok": True}])
    monkeypatch.setattr(api.TaskScheduler, "unregister", lambda _: [{"kind": "morning", "ok": True}])
    # HTTP가 실제 모델이나 Outlook을 실행하지 않도록 큐 처리만 한다.
    monkeypatch.setattr(BuildWorker, "run_next", lambda *_: False)
    settings = Settings(data_dir=tmp_path)
    with TestClient(create_app(settings), base_url="http://127.0.0.1:8765") as client:
        store = open_store(tmp_path)
        with store.batch() as conn:
            conn.execute("INSERT INTO source(kind,path,display_name) VALUES ('pst','fake','PST')")
            conn.execute("INSERT INTO source(kind,display_name) VALUES ('outlook','Outlook')")
        assert client.get("/api/schedule").json()["items"][0]["registered"] is False
        assert client.post("/api/schedule/register", json={"morning": "09:20"}).status_code == 200
        assert client.post("/api/schedule/register", json={"morning": "29:20"}).status_code == 422
        assert client.post("/api/schedule/unregister").status_code == 200
        assert client.post("/api/sources/1/fallback", json={"enabled": True}).status_code == 200
        assert client.post("/api/sources/2/fallback", json={"enabled": True}).status_code == 400
        assert client.get("/api/sources").json()["items"][0]["fallback"] is True
        a = client.post("/api/runs/nightly").json()["id"]
        assert client.post("/api/runs/nightly").json()["id"] == a
        with store.batch() as conn:
            conn.execute("UPDATE build SET state='running' WHERE id=?", (a,))
        assert client.post("/api/runs/hourly").json() == {"id": None, "status": "skipped"}
        assert client.post("/api/runs/unknown").status_code == 422
        assert client.post("/api/runs/sync", headers={"Origin": "https://evil.example"}).status_code == 403
        assert client.post("/api/runs/sync", headers={"Host": "evil.example"}).status_code == 400
        assert (
            json.loads(
                store.writer.execute("SELECT value FROM setting WHERE key='schedule.morning'").fetchone()[0]
            )
            == "09:20"
        )
        store.close()
