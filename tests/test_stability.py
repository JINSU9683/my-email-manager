"""서버 안정성 묶음의 동시성·지연·민감 정보 회귀 시험."""

from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from mailmgr.app.assembly import open_store
from mailmgr.app.build.worker import BuildWorker, enqueue
from mailmgr.app.config import Settings
from mailmgr.app.server import create_app
from mailmgr.core.jobs import BatchContext, BatchResult
from mailmgr.core.store import Store


@pytest.mark.timing
def test_activity_pause_resume_and_manual_pause(tmp_path: Path) -> None:
    now = [100.0]
    store = open_store(tmp_path)
    seen: list[object] = []

    class Slow:
        kind = "slow"

        def run_batch(self, ctx: BatchContext, cursor: object) -> BatchResult:
            seen.append(cursor)
            time.sleep(0.05)
            worker.activity()
            return BatchResult(1, 1, False)

    worker = BuildWorker(Settings(data_dir=tmp_path), lambda *_: {"slow": Slow()}, clock=lambda: now[0])
    bid = enqueue(store, "retry", steps=[("slow", {})])
    started = time.monotonic()
    assert worker.run_next(store)
    assert time.monotonic() - started < 5
    assert tuple(store.writer.execute("SELECT state,pause_reason FROM build").fetchone()) == (
        "paused",
        "user_active",
    )
    now[0] += 599
    assert not worker.run_next(store)
    now[0] += 2
    assert worker.run_next(store)
    assert seen == [None, 1]
    worker.pause(bid)
    now[0] += 1000
    assert worker.run_next(store)
    assert not worker.run_next(store)
    assert store.writer.execute("SELECT state FROM build").fetchone()[0] == "paused"
    worker.resume_now(store)
    assert store.writer.execute("SELECT state FROM build").fetchone()[0] == "paused"
    store.close()


def test_build_the_user_just_started_runs_despite_recent_activity(tmp_path: Path) -> None:
    now = [100.0]
    store = open_store(tmp_path)
    ran: list[object] = []

    class Once:
        kind = "once"

        def run_batch(self, ctx: BatchContext, cursor: object) -> BatchResult:
            ran.append(cursor)
            return BatchResult(None, 1, True)

    worker = BuildWorker(Settings(data_dir=tmp_path), lambda *_: {"once": Once()}, clock=lambda: now[0])
    worker.activity()  # 방금 메일함을 봤다
    enqueue(store, "retry", steps=[("once", {})])
    worker.user_started()  # 이어서 PST 추가·적재 시작을 직접 눌렀다
    assert worker.run_next(store)
    assert ran == [None]
    assert store.writer.execute("SELECT state FROM build").fetchone()[0] == "done"
    store.close()


def test_user_started_builds_clear_activity_pause(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    started: list[int] = []
    monkeypatch.setattr(BuildWorker, "user_started", lambda self: started.append(1))
    app = create_app(Settings(data_dir=tmp_path, web_dist=tmp_path / "none"))
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        assert client.post("/api/builds", json={"kind": "rules"}).status_code == 200
    assert started == [1]


def test_activity_paths_exclude_polling(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paths: list[int] = []
    monkeypatch.setattr(BuildWorker, "activity", lambda self: paths.append(1))
    app = create_app(Settings(data_dir=tmp_path, web_dist=tmp_path / "none"))
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        for path in ("/api/health", "/api/builds/current", "/api/search/settings", "/missing"):
            client.get(path)
        assert not paths
        for path in (
            "/api/mailbox",
            "/api/mailbox/facets",
            "/api/mails/999/body",
            "/api/mails/999/images/bad",
        ):
            client.get(path)
        client.post("/api/search", json={"question": " "})
        assert len(paths) == 5
        assert client.post("/api/builds/resume-now").status_code == 200


@pytest.mark.timing
def test_mailbox_and_viewer_remain_responsive_during_build(tmp_path: Path) -> None:
    entered = threading.Event()
    release = threading.Event()

    class Slow:
        kind = "slow"

        def run_batch(self, ctx: BatchContext, cursor: object) -> BatchResult:
            ctx.conn.execute("INSERT INTO setting VALUES('stability','true')")
            entered.set()
            assert release.wait(10)
            return BatchResult(None, 1, True)

    app = create_app(Settings(data_dir=tmp_path, web_dist=tmp_path / "none"))
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        worker = app.state.worker
        worker.factory = lambda *_: {"slow": Slow()}
        store = Store(tmp_path)
        with store.batch() as conn:
            conn.execute(
                "INSERT INTO mail(id,subject,is_restored,created_at) VALUES(1,'sample',1,'2026-11-11')"
            )
            conn.execute("INSERT INTO mail_body VALUES(1,'plain','sample body',1,'')")
            conn.execute("INSERT INTO triage_override VALUES(1,'indexed','now')")
        enqueue(store, "retry", steps=[("slow", {})])
        store.close()
        worker.wake()
        try:
            assert entered.wait(5)
            started = time.monotonic()
            assert client.get("/api/mailbox").status_code == 200
            assert client.get("/api/mails/1/body").status_code == 200
            assert time.monotonic() - started < 3
        finally:
            release.set()


@pytest.mark.timing
def test_reader_is_not_blocked_by_uncommitted_writer(tmp_path: Path) -> None:
    store = open_store(tmp_path)
    with store.batch() as writer:
        writer.execute("INSERT INTO setting VALUES('uncommitted','true')")

        def read() -> tuple[object, object]:
            own = Store(tmp_path)
            try:
                with closing(own.reader()) as conn:
                    return conn.execute("PRAGMA journal_mode").fetchone()[0], conn.execute(
                        "SELECT value FROM setting WHERE key='uncommitted'"
                    ).fetchone()
            finally:
                own.close()

        with ThreadPoolExecutor() as pool:
            assert pool.submit(read).result(timeout=2) == ("wal", None)
        assert writer.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
    store.close()


def test_server_log_records_slow_requests_and_safe_exceptions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mailmgr.app import observability

    now = 0.0
    monkeypatch.setattr(observability, "perf_counter", lambda: now)
    settings = Settings(data_dir=tmp_path, web_dist=tmp_path / "none")
    app = create_app(settings)

    @app.get("/slow/{private}")
    async def slow(private: str) -> dict[str, bool]:
        nonlocal now
        now += 1.05
        return {"ok": True}

    @app.get("/broken")
    async def broken() -> None:
        raise ValueError("private-mail api-key-secret")

    with TestClient(app, base_url="http://127.0.0.1:8765", raise_server_exceptions=False) as client:
        assert client.get("/slow/private-mail?q=api-key-secret").status_code == 200
        assert client.get("/broken").status_code == 500
        logging.getLogger("uvicorn.error").error("private-mail api-key-secret")
    output = (tmp_path / "logs/server.log").read_text(encoding="utf-8")
    assert "slow_request" in output and "/slow/{private}" in output
    assert "ValueError" in output and "uvicorn.error" in output
    assert "private-mail" not in output and "api-key-secret" not in output


@pytest.mark.timing
def test_slow_viewer_parsing_does_not_block_health(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from mailmgr.features.ingestion.read import MailReader

    entered = threading.Event()
    release = threading.Event()

    def slow(*_: object) -> None:
        entered.set()
        assert release.wait(5)
        return None

    monkeypatch.setattr(MailReader, "read", slow)
    with (
        TestClient(create_app(Settings(data_dir=tmp_path)), base_url="http://127.0.0.1:8765") as client,
        ThreadPoolExecutor() as pool,
    ):
        request = pool.submit(client.get, "/api/mails/1/body")
        try:
            assert entered.wait(2)
            assert pool.submit(client.get, "/api/health").result(timeout=1).status_code == 200
        finally:
            release.set()
        assert request.result(timeout=2).status_code == 404


def test_search_warmup_is_background_local_and_reports_components(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mailmgr.app import search_runtime
    from mailmgr.app.build import models

    entered = threading.Event()
    release = threading.Event()
    calls: list[object] = []
    store = open_store(tmp_path)
    with store.batch() as conn:
        conn.execute("INSERT INTO setting VALUES('embedding.model','\"fake\"')")
        conn.execute("INSERT INTO setting VALUES('setup.ollama_tested','true')")
    store.close()
    monkeypatch.setattr(models, "cached_model", lambda _: True)

    class FakeHost:
        def __init__(self, _: Path) -> None:
            self.options: dict[str, object] = {}
            self.pid = None
            self.state = "starting"

        def start(self) -> None:
            entered.set()
            assert release.wait(5)
            calls.append("embedding")
            self.state = "ready"

        def status(self) -> dict[str, object]:
            return {"state": self.state, "query_ready": self.state == "ready"}

        def close(self) -> None:
            release.set()

    monkeypatch.setattr(search_runtime, "ModelHost", FakeHost)
    monkeypatch.setattr(
        search_runtime, "warm", lambda url, model, *, num_ctx: calls.append((url, model, num_ctx)) or True
    )
    monkeypatch.setattr(search_runtime.SearchRuntime, "_unload_ollama", lambda self: None)
    monkeypatch.setattr(search_runtime.GpuMonitor, "check", lambda *_: None)
    with TestClient(create_app(Settings(data_dir=tmp_path)), base_url="http://127.0.0.1:8765") as client:
        assert entered.wait(3)
        status = client.get("/api/health").json()["search_warmup"]
        assert status["ready"] is False
        release.set()
        for _ in range(100):
            status = client.get("/api/health").json()["search_warmup"]
            if status["ready"]:
                break
            time.sleep(0.01)
        assert status == {
            "ready": True,
            "embedding": "ready",
            "rewrite": "ready",
            "model_process": "ready",
        }
        assert calls[0] == "embedding" and calls[1][0] == "http://127.0.0.1:11434"
        assert calls[1][2] == 32768  # 질의 변환 단계와 같은 문맥 길이로 올린다


def test_application_handlers_use_one_item_transactions(tmp_path: Path) -> None:
    from mailmgr.app.assembly import handlers

    store = open_store(tmp_path)
    jobs = handlers(store, Settings(data_dir=tmp_path), None)
    for kind, handler in jobs.items():
        if hasattr(handler, "batch_size"):
            assert handler.batch_size == 1, kind
    store.close()


def test_activity_pause_returns_build_gpu_lease(tmp_path: Path) -> None:
    from mailmgr.app.search_runtime import SearchRuntime
    from mailmgr.core.jobs import GpuLease

    store = open_store(tmp_path)
    released: list[str] = []
    runtime = SearchRuntime(Settings(data_dir=tmp_path))
    runtime.lease = GpuLease(
        {"embedding": lambda: released.append("embedding"), "ollama": lambda: None, "reranker": lambda: None}
    )

    class Background:
        kind = "background"

        def run_batch(self, ctx: BatchContext, cursor: object) -> BatchResult:
            runtime.lease.acquire("embedding")
            worker.activity()
            return BatchResult(1, 1, False)

    worker = BuildWorker(
        Settings(data_dir=tmp_path), lambda *_: {"background": Background()}, runtime=runtime
    )
    enqueue(store, "retry", steps=[("background", {})])
    assert worker.run_next(store)
    assert runtime.lease.owner is None and released == ["embedding"]
    with runtime.lease.query_use("rewrite") as available:
        assert available
    runtime.close()
    store.close()


def test_build_exception_is_in_server_log(tmp_path: Path) -> None:
    app = create_app(Settings(data_dir=tmp_path))

    class Broken:
        kind = "broken"

        def run_batch(self, ctx: BatchContext, cursor: object) -> BatchResult:
            raise ValueError("private-mail api-key-secret")

    with TestClient(app, base_url="http://127.0.0.1:8765"):
        app.state.worker.factory = lambda *_: {"broken": Broken()}
        bid = app.state.worker.execute(lambda store: enqueue(store, "retry", steps=[("broken", {})])).result(
            2
        )
        app.state.worker.wake()
        store = Store(tmp_path)
        try:
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                if (
                    store.writer.execute("SELECT state FROM build WHERE id=?", (bid,)).fetchone()[0]
                    == "failed"
                ):
                    break
                time.sleep(0.01)
            else:
                pytest.fail("실패 빌드 상태를 받지 못했습니다")
        finally:
            store.close()
    output = (tmp_path / "logs/server.log").read_text(encoding="utf-8")
    assert "job_exception" in output and "ValueError" in output
    assert "private-mail" not in output and "api-key-secret" not in output


def test_server_log_is_flushed_before_forced_shutdown(tmp_path: Path) -> None:
    import subprocess
    import sys

    script = """
import logging, sys
from pathlib import Path
from mailmgr.app.observability import server_logging
server_logging(Path(sys.argv[1]))
try:
    raise RuntimeError('private-mail api-key-secret')
except RuntimeError:
    logging.getLogger('mailmgr.test').exception('private-mail')
print('ready', flush=True)
sys.stdin.read()
"""
    process = subprocess.Popen(
        [sys.executable, "-c", script, str(tmp_path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert process.stdout is not None and process.stdout.readline().strip() == "ready"
        process.kill()
        process.wait(timeout=5)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        if process.stdin:
            process.stdin.close()
        if process.stdout:
            process.stdout.close()
    output = (tmp_path / "logs/server.log").read_text(encoding="utf-8")
    assert "RuntimeError" in output and "private-mail" not in output and "api-key-secret" not in output


def test_server_log_retention_is_daily_fourteen_days(tmp_path: Path) -> None:
    from mailmgr.app.observability import close_logging, server_logging

    state = server_logging(tmp_path)
    try:
        assert state[0].when == "MIDNIGHT" and state[0].backupCount == 14
    finally:
        close_logging(state)
