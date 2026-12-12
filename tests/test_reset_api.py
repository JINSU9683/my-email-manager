"""초기화 요청·서버 다시 켜기·시작 시 바꾸기·정기 실행 막기(가져오기 초기화 설계 "흐름")."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mailmgr.app import reset
from mailmgr.app.build.worker import BuildWorker
from mailmgr.app.config import Settings
from mailmgr.app.reset import REQUEST_FILE, RESTART_EXIT, apply_pending_reset, request_reset
from mailmgr.app.server import create_app
from test_reset import STAMP, _seed

BASE = "http://127.0.0.1:8765"


@pytest.fixture(autouse=True)
def _no_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    # 실제 처리기가 가짜 경로의 PST·Outlook을 읽으러 가지 않게 한다.
    monkeypatch.setattr(BuildWorker, "start", lambda self: None)


def _app(data: Path) -> tuple[FastAPI, list[str]]:
    app = create_app(Settings(data_dir=data))
    calls: list[str] = []
    app.state.request_restart = lambda: calls.append("restart")
    return app, calls


def test_reset_requires_confirmation(tmp_path: Path) -> None:
    app, calls = _app(tmp_path)
    with TestClient(app, base_url=BASE) as client:
        assert client.post("/api/reset/import", json={"confirmed": False}).status_code == 400
    assert not (tmp_path / REQUEST_FILE).exists() and calls == []


def test_reset_request_writes_file_and_restarts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MAILMGR_RESTARTABLE", "1")
    app, calls = _app(tmp_path)
    with TestClient(app, base_url=BASE) as client:
        response = client.post("/api/reset/import", json={"confirmed": True})
        assert response.status_code == 200 and response.json()["restarting"] is True
        assert client.get("/api/reset").json()["pending"] is True
    assert (tmp_path / REQUEST_FILE).exists() and calls == ["restart"]


def test_not_restartable_does_not_exit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MAILMGR_RESTARTABLE", raising=False)
    app, calls = _app(tmp_path)
    with TestClient(app, base_url=BASE) as client:
        body = client.post("/api/reset/import", json={"confirmed": True}).json()
        assert body["restarting"] is False
        assert client.get("/api/reset").json()["restartable"] is False
    assert calls == [] and (tmp_path / REQUEST_FILE).exists()


def test_reset_request_is_idempotent(tmp_path: Path) -> None:
    app, _ = _app(tmp_path)
    with TestClient(app, base_url=BASE) as client:
        for _ in range(2):
            assert client.post("/api/reset/import", json={"confirmed": True}).status_code == 200
    assert [p.name for p in tmp_path.iterdir() if p.name == REQUEST_FILE] == [REQUEST_FILE]


def test_reset_rejects_foreign_origin(tmp_path: Path) -> None:
    app, _ = _app(tmp_path)
    with TestClient(app, base_url=BASE) as client:
        response = client.post(
            "/api/reset/import", json={"confirmed": True}, headers={"Origin": "http://evil.test"}
        )
        assert response.status_code == 403
    assert not (tmp_path / REQUEST_FILE).exists()


def test_folder_sizes_are_measured_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """설정 → 일반을 열 때마다 폴더 전체를 훑지 않는다(회사 PC에서 매번 6~16초, 2026-12-13)."""
    data = tmp_path / "MailManager"
    _seed(data)
    request_reset(data, now="t")
    apply_pending_reset(data, None, stamp=STAMP)
    backup = f"MailManager.before-reset-{STAMP}"
    measured: list[str] = []
    real = reset.folder_size

    def counted(path: Path) -> int:
        measured.append(path.name)
        return real(path)

    monkeypatch.setattr(reset, "folder_size", counted)
    app, _ = _app(data)
    with TestClient(app, base_url=BASE) as client:
        first, second = (client.get("/api/reset").json() for _ in range(2))
        assert sorted(measured) == sorted(["MailManager", backup])
        assert first["data_bytes"] == second["data_bytes"] > 0
        assert first["backups"] == second["backups"] == [{"name": backup, "bytes": real(tmp_path / backup)}]
        # 지운 폴더는 기억한 크기가 있어도 바로 사라진다.
        assert client.post("/api/reset/backups/delete", json={"name": backup}).status_code == 200
        assert client.get("/api/reset").json()["backups"] == []


def test_start_initial_after_swap(tmp_path: Path) -> None:
    data = tmp_path / "MailManager"
    _seed(data)
    request_reset(data, now="t")
    apply_pending_reset(data, None, stamp=STAMP)
    app, _ = _app(data)
    with TestClient(app, base_url=BASE) as client:
        status = client.get("/api/reset").json()
        assert status["last"]["unlinkable"] == 1
        assert [b["name"] for b in status["backups"]] == [f"MailManager.before-reset-{STAMP}"]
        assert status["mails"] == 0
    store = app.state.store
    assert [tuple(r) for r in store.reader().execute("SELECT kind,state FROM build")] == [
        ("initial", "queued")
    ]


def test_reset_while_build_running_starts_one_new_initial(tmp_path: Path) -> None:
    data = tmp_path / "MailManager"
    _seed(data)  # 옛 DB에 running 처음 가져오기가 있다
    request_reset(data, now="t")
    apply_pending_reset(data, None, stamp=STAMP)
    for _ in range(2):  # 다시 켜도 처음 가져오기는 하나
        app, _ = _app(data)
        with TestClient(app, base_url=BASE):
            pass
    from mailmgr.app.assembly import open_store

    store = open_store(data)
    try:
        rows = [tuple(r) for r in store.writer.execute("SELECT kind FROM build")]
        assert rows == [("initial",)]
        assert (
            store.writer.execute("SELECT 1 FROM setting WHERE key='reset.start_initial'").fetchone() is None
        )
    finally:
        store.close()


def test_blocked_reset_is_reported(tmp_path: Path) -> None:
    (tmp_path / "reset-error.json").write_text(
        json.dumps({"at": "t", "message": "초기화하지 못했습니다"}), encoding="utf-8"
    )
    app, _ = _app(tmp_path)
    with TestClient(app, base_url=BASE) as client:
        assert client.get("/api/reset").json()["blocked"] == "초기화하지 못했습니다"


def test_backups_delete_api(tmp_path: Path) -> None:
    data = tmp_path / "MailManager"
    _seed(data)
    request_reset(data, now="t")
    apply_pending_reset(data, None, stamp=STAMP)
    app, _ = _app(data)
    with TestClient(app, base_url=BASE) as client:
        name = f"MailManager.before-reset-{STAMP}"
        assert client.post("/api/reset/backups/delete", json={"name": "../x"}).status_code == 400
        assert client.post("/api/reset/backups/delete", json={"name": name}).status_code == 200
        assert client.get("/api/reset").json()["backups"] == []


def test_run_once_skips_when_reset_pending(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from mailmgr.app.build import run_cli

    monkeypatch.setattr(run_cli, "request_server", lambda *_: False)
    request_reset(tmp_path, now="t")
    assert run_cli.run_once(Settings(data_dir=tmp_path), "hourly") == 0
    assert not (tmp_path / "mail.db").exists()
    assert "reset_pending" in (tmp_path / "logs" / "run.log").read_text(encoding="utf-8")


def test_serve_exits_with_restart_code(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import uvicorn

    from mailmgr.app import cli

    def run(self: uvicorn.Server, sockets: object = None) -> None:
        self.config.app.state.request_restart()
        assert self.should_exit

    monkeypatch.setattr(uvicorn.Server, "run", run)
    with pytest.raises(SystemExit) as exc:
        cli.main(["serve", "--data-dir", str(tmp_path)])
    assert exc.value.code == RESTART_EXIT


def test_serve_applies_pending_reset_first(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import uvicorn

    from mailmgr.app import cli

    data = tmp_path / "MailManager"
    _seed(data)
    request_reset(data, now="t")
    monkeypatch.setattr(uvicorn.Server, "run", lambda self, sockets=None: None)
    cli.main(["serve", "--data-dir", str(data)])
    assert [p.name for p in tmp_path.iterdir() if "before-reset" in p.name]
    assert not (data / REQUEST_FILE).exists()


def test_serve_reports_blocked_reset(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import uvicorn

    from mailmgr.app import cli, reset

    data = tmp_path / "MailManager"
    _seed(data)
    request_reset(data, now="t")

    def blocked(*_: object, **__: object) -> None:
        raise reset.ResetBlocked("열려 있음")

    monkeypatch.setattr(reset, "apply_pending_reset", blocked)
    monkeypatch.setattr(uvicorn.Server, "run", lambda self, sockets=None: None)
    cli.main(["serve", "--data-dir", str(data)])
    error = json.loads((data / "reset-error.json").read_text(encoding="utf-8"))
    assert "다시 켜" in error["message"] and (data / REQUEST_FILE).exists()
