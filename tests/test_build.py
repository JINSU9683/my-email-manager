from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from mailmgr.app.assembly import open_store
from mailmgr.app.config import Settings
from mailmgr.app.server import create_app
from mailmgr.core.jobs import BatchContext, BatchResult
from mailmgr.core.store import Store


def test_build_queue_order_and_fresh_handlers(tmp_path: Path) -> None:
    from mailmgr.app.build.worker import PIPELINE, WAVE_PIPELINE, BuildWorker, enqueue

    settings = Settings(data_dir=tmp_path)
    store = open_store(tmp_path)
    calls: list[str] = []
    generations: list[int] = []

    class Handler:
        def __init__(self, kind: str) -> None:
            self.kind = kind

        def run_batch(self, ctx: BatchContext, cursor: object) -> BatchResult:
            calls.append(self.kind)
            return BatchResult(None, 1, True, 1)

    def factory(*_: object) -> dict[str, Handler]:
        generations.append(1)
        return {kind: Handler(kind) for kind in PIPELINE}

    first = enqueue(store, "initial")
    second = enqueue(store, "pst_add")
    worker = BuildWorker(settings, factory=factory)
    while worker.run_next(store):
        pass
    # 초기 적재는 첫 배치만 하고 끝낸다. 해석·정리 단계는 PST 추가처럼 모든 배치를 도는 빌드가 붙인다.
    expected = [
        *WAVE_PIPELINE,
        "interpretation.recent",
        "interpretation.signatures",
        "interpretation.person_cards",
        "ingestion.okf_render",
        "search.index",
    ]
    assert calls == [*WAVE_PIPELINE, *expected]
    assert len(generations) == 3
    assert [r[0] for r in store.writer.execute("SELECT state FROM build ORDER BY id")] == ["done", "done"]
    assert first < second
    store.close()


def test_pause_restart_and_failed_stage_resume(tmp_path: Path) -> None:
    from mailmgr.app.build.worker import BuildWorker, enqueue, resume

    settings = Settings(data_dir=tmp_path)
    store = open_store(tmp_path)
    cursors: list[object] = []
    fail = True

    class Handler:
        kind = "test"

        def run_batch(self, ctx: BatchContext, cursor: object) -> BatchResult:
            nonlocal fail
            cursors.append(cursor)
            if cursor is None:
                worker.pause(bid)
                return BatchResult(1, 1, False, 2)
            if fail:
                fail = False
                raise RuntimeError("시험 실패")
            return BatchResult(2, 1, True, 2)

    bid = enqueue(store, "retry", steps=[("test", {})])
    worker = BuildWorker(settings, factory=lambda *_: {"test": Handler()})
    worker.run_next(store)
    assert store.writer.execute("SELECT state FROM build").fetchone()[0] == "paused"
    # paused 빌드는 서버가 다시 떠도 자동으로 돌지 않는다.
    worker = BuildWorker(settings, factory=lambda *_: {"test": Handler()})
    assert not worker.run_next(store)
    resume(store, bid)
    worker.run_next(store)
    assert store.writer.execute("SELECT state FROM build").fetchone()[0] == "failed"
    resume(store, bid)
    # 재시작 때 남아 있는 running 빌드도 같은 job·체크포인트로 이어 한다.
    with store.batch() as conn:
        conn.execute("UPDATE build SET state='running'")
    worker.run_next(store)
    assert cursors == [None, 1, 1]
    assert store.writer.execute("SELECT COUNT(*) FROM job").fetchone()[0] == 1
    assert store.writer.execute("SELECT state FROM build").fetchone()[0] == "done"
    store.close()


def test_setup_api_guards_and_local_selection(tmp_path: Path) -> None:
    settings = Settings(data_dir=tmp_path / "data", web_dist=tmp_path / "no-web")
    model = tmp_path / "model"
    model.mkdir()
    (model / "modules.json").write_text("[]", encoding="utf-8")
    (model / "config_sentence_transformers.json").write_text("{}", encoding="utf-8")
    with TestClient(create_app(settings), base_url="http://127.0.0.1:8765") as client:
        assert client.get("/api/setup").json()["completed"] is False
        assert client.post("/api/setup/complete").status_code == 409
        assert client.post("/api/index/rebuild", json={"model": str(model)}).status_code == 422
        assert client.post("/api/embedding/select", json={"model": "unknown"}).status_code == 400
        assert client.post("/api/embedding/select", json={"model": str(model)}).json()["state"] == "ready"
        assert client.get("/api/setup").json()["embedding_model"] == str(model.resolve())
        assert (
            client.post("/api/sources/pst", json={"paths": [str(model)]}).json()["items"][0]["status"]
            == "error"
        )
        store = open_store(settings.data_dir)
        with store.batch() as conn:
            conn.execute("INSERT INTO setting VALUES ('embedding.dim', '1024')")
        store.close()
        assert client.post("/api/embedding/select", json={"model": str(model)}).status_code == 409


def test_search_reset_preserves_user_and_mail_data(tmp_path: Path) -> None:
    from mailmgr.features.search.service import clear_index

    store = open_store(tmp_path)
    with store.batch() as conn:
        conn.execute("INSERT INTO setting VALUES ('test', ?)", (json.dumps("유지"),))
        conn.execute("INSERT INTO mail (subject, created_at) VALUES ('유지할 메일', '2026-11-09')")
        conn.execute("INSERT INTO mail_fts(rowid, subject) VALUES (1, '검색')")
        clear_index(conn)
    assert store.writer.execute("SELECT COUNT(*) FROM mail_fts").fetchone()[0] == 0
    assert store.writer.execute("SELECT subject FROM mail").fetchone()[0] == "유지할 메일"
    assert (
        json.loads(store.writer.execute("SELECT value FROM setting WHERE key='test'").fetchone()[0]) == "유지"
    )
    store.close()


def test_setup_can_complete_after_first_wave_while_background_is_paused(tmp_path: Path) -> None:
    settings = Settings(data_dir=tmp_path / "data")
    store = open_store(settings.data_dir)
    with store.batch() as conn:
        conn.execute(
            "INSERT INTO build(kind,state,params,created_at) VALUES ('initial','paused',?, '2026-11-10')",
            (json.dumps({"wave_mode": True, "usable": True}),),
        )
    store.close()
    with TestClient(create_app(settings), base_url="http://127.0.0.1:8765") as client:
        assert client.get("/api/setup").json()["current_step"] == 6
        assert client.get("/api/builds/current").json()["items"][0]["usable"] is True
        assert client.post("/api/setup/complete").status_code == 200
        assert client.get("/api/setup").json()["completed"] is True


def test_selecting_embedding_model_warms_search_query_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 서버 시작 뒤 고른 모델도 검색용 CPU 사본을 미리 불러 둬야 첫 대체 검색이 약 4초를 기다리지 않는다.
    from mailmgr.app.search_runtime import SearchRuntime

    warmed: list[str] = []
    monkeypatch.setattr(SearchRuntime, "warm_query", lambda self: warmed.append(self.embedding.model_name))
    settings = Settings(data_dir=tmp_path / "data", web_dist=tmp_path / "no-web")
    model = tmp_path / "model"
    model.mkdir()
    (model / "modules.json").write_text("[]", encoding="utf-8")
    (model / "config_sentence_transformers.json").write_text("{}", encoding="utf-8")
    with TestClient(create_app(settings), base_url="http://127.0.0.1:8765") as client:
        assert client.post("/api/embedding/select", json={"model": "unknown"}).status_code == 400
        assert warmed == []
        assert client.post("/api/embedding/select", json={"model": str(model)}).status_code == 200
        assert len(warmed) == 1


def test_model_vram_and_offline_validation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from mailmgr.app.build import models

    monkeypatch.setattr(models, "gpu_info", lambda: [{"name": "8GB", "vram_bytes": 8 * 1024**3}])
    candidates = models.candidates()
    assert candidates[0]["model"] == "nlpai-lab/KURE-v3"
    assert candidates[0]["score"] == "0.8027"
    assert candidates[-1]["available"] is False
    with pytest.raises(ValueError, match="VRAM"):
        models.validate_model("Qwen/Qwen3-Embedding-4B")
    with pytest.raises(ValueError):
        models.validate_model(str(tmp_path))


def test_shutdown_stops_after_committed_batch_and_restart_continues(tmp_path: Path) -> None:
    from mailmgr.app.build.worker import BuildWorker, enqueue

    settings = Settings(data_dir=tmp_path)
    store = open_store(tmp_path)
    entered, release = threading.Event(), threading.Event()
    connections: list[int] = []

    class Handler:
        kind = "test"

        def run_batch(self, ctx: BatchContext, cursor: object) -> BatchResult:
            connections.append(threading.get_ident())
            if cursor is None:
                entered.set()
                assert release.wait(5)
                return BatchResult(1, 1, False, 2)
            return BatchResult(2, 1, True, 2)

    enqueue(store, "retry", steps=[("test", {})])
    worker = BuildWorker(settings, factory=lambda *_: {"test": Handler()})
    worker.start()
    assert entered.wait(5)
    stopper = threading.Thread(target=worker.close)
    stopper.start()
    assert worker._stop.wait(5)
    release.set()
    stopper.join(5)
    assert not stopper.is_alive()
    assert connections == [connections[0]] and connections[0] != threading.get_ident()
    assert store.writer.execute("SELECT state FROM build").fetchone()[0] == "running"
    restarted = BuildWorker(settings, factory=lambda *_: {"test": Handler()})
    restarted.run_next(store)
    assert store.writer.execute("SELECT progress_done FROM job").fetchone()[0] == 2
    store.close()


def test_environment_and_desktop_routes_use_only_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mailmgr.app.build import api, env

    monkeypatch.setattr(env, "gpu_info", lambda: [{"name": "시험 GPU", "vram_bytes": 8 * 1024**3}])
    monkeypatch.setattr(env, "outlook_installed", lambda: True)
    monkeypatch.setattr(env, "outlook_running", lambda: False)
    monkeypatch.setattr(
        env, "ollama_status", lambda _: {"running": True, "models": [], "missing": ["gemma4:e4b"]}
    )
    result = env.inspect_environment(tmp_path, "http://127.0.0.1:11434")
    assert result["items"][0]["status"] == "ok"
    assert result["items"][1]["status"] == "warning"
    assert result["items"][2]["status"] == "problem"
    assert "ollama pull gemma4:e4b" in result["items"][2]["detail"]
    monkeypatch.setattr(api, "browse_pst", lambda: [r"C:\사본\sample.pst"])
    folder = {"entry_id": "f1", "store_id": "s1", "name": "받은편지함", "path": "계정/받은편지함", "count": 2}
    monkeypatch.setattr(api, "outlook_folders", lambda: [folder])
    monkeypatch.setattr(api, "add_outlook", lambda *_: [1])
    with TestClient(create_app(Settings(data_dir=tmp_path)), base_url="http://127.0.0.1:8765") as client:
        assert client.get("/api/setup/env").json()["gpus"][0]["name"] == "시험 GPU"
        assert len(client.get("/api/embedding/candidates").json()["items"]) == 4
        assert client.post("/api/sources/pst/browse").json()["paths"] == [r"C:\사본\sample.pst"]
        assert client.post("/api/outlook/folders").json()["items"] == [folder]
        assert client.post("/api/sources/outlook", json={"folders": [folder]}).json()["source_ids"] == [1]
        assert client.post("/api/sources/outlook", json={"folders": []}).status_code == 422
        assert client.post("/api/sources/999/unregister").status_code == 404


def test_endpoint_keys_never_reflected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from mailmgr.app.build import api
    from mailmgr.core.llm import MemoryCredentialStore

    creds = MemoryCredentialStore()
    monkeypatch.setattr(api, "WindowsCredentialStore", lambda: creds)

    class Gateway:
        credentials = creds

        async def atest_endpoint(self, *args: object, **kwargs: object) -> tuple[bool, float, str]:
            return False, 0.1, "provider reflected test-secret-key"

    monkeypatch.setattr(api, "gateway", lambda _: Gateway())
    settings = Settings(data_dir=tmp_path)
    with TestClient(create_app(settings), base_url="http://127.0.0.1:8765") as client:
        response = client.post(
            "/api/llm/endpoints",
            json={
                "name": "fake",
                "kind": "openai",
                "base_url": "https://example.invalid/v1",
                "api_key": "test-secret-key",
            },
        )
        assert response.status_code == 200
        assert creds.get("fake") == "test-secret-key"
        assert "test-secret-key" not in client.get("/api/llm/endpoints").text
        response = client.post("/api/llm/endpoints/fake/test", json={"model": "fake"})
        assert response.status_code == 200 and response.json()["ok"] is False
        assert "test-secret-key" not in response.text
        response = client.post("/api/llm/endpoints", json={"name": {}, "api_key": "test-secret-key"})
        assert response.status_code == 422 and "test-secret-key" not in response.text
        assert b"test-secret-key" not in (tmp_path / "mail.db").read_bytes()
        assert (
            client.post(
                "/api/llm/endpoints", json={"name": "bad", "base_url": "https://key@host"}
            ).status_code
            == 400
        )


def test_download_reports_bytes_without_loading_torch(monkeypatch: pytest.MonkeyPatch) -> None:
    from mailmgr.app.build import models

    manager = models.ModelDownloads()
    observed = []

    def snapshot(*args: object, **kwargs: object) -> str:
        bar = kwargs["tqdm_class"](
            total=1000, initial=0, unit="B", desc="Reconstructing (incomplete total...)"
        )
        bar.update(250)
        observed.append(manager.status())
        bar.close()
        return "cached"

    monkeypatch.setattr(models, "snapshot_download", snapshot)
    monkeypatch.setattr(models, "cached_model", lambda _: True)
    manager._download("nlpai-lab/KURE-v3")
    assert observed[0]["received_bytes"] == 250
    assert observed[0]["total_bytes"] == 1000
    assert manager.status()["state"] == "ready"


def test_build_api_routes_and_confirmed_rebuild(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from mailmgr.app import server
    from mailmgr.app.build.worker import PIPELINE, BuildWorker

    # 가짜 빌드 경로 시험에서 실제 로컬 모델 예열·종료에 기대지 않는다.
    monkeypatch.setattr(server.SearchRuntime, "start_warmup", lambda self: None)

    class Handler:
        def __init__(self, kind: str) -> None:
            self.kind = kind

        def run_batch(self, ctx: BatchContext, cursor: object) -> BatchResult:
            return BatchResult(None, 1, True, 1)

    monkeypatch.setattr(
        server,
        "BuildWorker",
        lambda settings: BuildWorker(settings, factory=lambda *_: {kind: Handler(kind) for kind in PIPELINE}),
    )
    model = tmp_path / "model"
    model.mkdir()
    (model / "modules.json").write_text("[]", encoding="utf-8")
    (model / "config_sentence_transformers.json").write_text("{}", encoding="utf-8")
    settings = Settings(data_dir=tmp_path / "data")
    store = open_store(settings.data_dir)
    with store.batch() as conn:
        conn.execute("INSERT INTO setting VALUES ('setup.ollama_tested','true')")
        conn.execute("INSERT INTO source(kind,display_name) VALUES ('outlook','시험 계정')")
    store.close()
    with TestClient(create_app(settings), base_url="http://127.0.0.1:8765") as client:
        assert client.post("/api/embedding/select", json={"model": str(model)}).status_code == 200
        response = client.post("/api/builds", json={"kind": "initial"})
        assert response.status_code == 200
        bid = response.json()["id"]
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            builds = client.get("/api/builds/current").json()["items"]
            if builds[0]["state"] == "done":
                break
            time.sleep(0.01)
        assert builds[0]["state"] == "done"
        # 초기 적재는 첫 배치로 끝나며 해석·정리 단계는 다음 정기 실행이 맡는다.
        deferred = {"interpretation.recent", "interpretation.signatures", "interpretation.person_cards"}
        assert [s["kind"] for s in builds[0]["steps"]] == [name for name in PIPELINE if name not in deferred]
        assert builds[0]["pausing"] is False
        assert client.get(f"/api/builds/{bid}/failures").json() == {"items": []}
        assert client.post(f"/api/builds/{bid}/retry", json={}).status_code == 409
        assert client.post(f"/api/builds/{bid}/pause").status_code == 409
        assert client.post("/api/builds/9999/resume").status_code == 404
        assert client.post("/api/setup/complete").status_code == 200
        assert client.get("/api/setup").json()["completed"] is True
        assert (
            client.post("/api/index/rebuild", json={"model": str(model), "confirmed": False}).status_code
            == 422
        )
        assert (
            client.post("/api/index/rebuild", json={"model": str(model), "confirmed": True}).status_code
            == 200
        )


def test_rebuild_restart_does_not_erase_newly_written_index(tmp_path: Path) -> None:
    from mailmgr.app.build.worker import BuildWorker, enqueue

    store = open_store(tmp_path)
    settings = Settings(data_dir=tmp_path)

    class Handler:
        kind = "search.index"

        def run_batch(self, ctx: BatchContext, cursor: object) -> BatchResult:
            if cursor is None:
                ctx.conn.execute("INSERT INTO mail_fts(rowid,subject) VALUES (1,'첫 묶음')")
                worker.pause(bid)
                return BatchResult(1, 1, False)
            assert ctx.conn.execute("SELECT COUNT(*) FROM mail_fts").fetchone()[0] == 1
            return BatchResult(2, 1, True)

    bid = enqueue(store, "rebuild_index", params={"model": "fake"})
    worker = BuildWorker(settings, factory=lambda *_: {"search.index": Handler()})
    worker.run_next(store)
    from mailmgr.app.build.worker import resume

    resume(store, bid)
    worker = BuildWorker(settings, factory=lambda *_: {"search.index": Handler()})
    worker.run_next(store)
    assert store.writer.execute("SELECT state FROM build").fetchone()[0] == "done"
    store.close()


def test_server_holds_process_run_lock(tmp_path: Path) -> None:
    from mailmgr.core.jobs import AlreadyRunningError, RunLock

    with (
        RunLock(tmp_path),
        pytest.raises(AlreadyRunningError),
        TestClient(create_app(Settings(data_dir=tmp_path)), base_url="http://127.0.0.1:8765"),
    ):
        pass


def test_worker_accepts_queue_commands_between_batches(tmp_path: Path) -> None:
    from mailmgr.app.build.worker import BuildWorker, enqueue

    store = open_store(tmp_path)
    entered, release = threading.Event(), threading.Event()
    calls = []

    class Handler:
        kind = "test"

        def run_batch(self, ctx: BatchContext, cursor: object) -> BatchResult:
            calls.append(ctx.job_id)
            if len(calls) == 1:
                entered.set()
                assert release.wait(5)
                return BatchResult(1, 1, False)
            return BatchResult(2, 1, True)

    first = enqueue(store, "retry", steps=[("test", {})])
    worker = BuildWorker(Settings(data_dir=tmp_path), factory=lambda *_: {"test": Handler()})
    worker.start()
    try:
        assert entered.wait(5)
        future = worker.execute(lambda own_store: enqueue(own_store, "retry", steps=[("test", {})]))
        assert not future.done()
        release.set()
        second = future.result(timeout=5)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            states = [r[0] for r in store.writer.execute("SELECT state FROM build ORDER BY id")]
            if states == ["done", "done"]:
                break
            time.sleep(0.01)
        assert states == ["done", "done"] and second > first
        assert calls[0] == calls[1] and calls[2] != calls[0]
    finally:
        release.set()
        worker.close()
        store.close()


def test_locked_pst_is_skipped_and_initial_build_continues(tmp_path: Path) -> None:
    from mailmgr.app.build.worker import PIPELINE, BuildWorker, enqueue
    from mailmgr.features.ingestion.adapters.pst import PstLockedError
    from mailmgr.features.ingestion.pst_job import PST_CAPTURE

    settings = Settings(data_dir=tmp_path)
    store = open_store(tmp_path)
    with store.batch() as conn:
        conn.execute(
            "INSERT INTO source (kind, path, display_name, status) VALUES ('pst','x.pst','백업','active')"
        )
    calls: list[str] = []

    class Locked:
        def run_batch(self, ctx: BatchContext, cursor: object) -> BatchResult:
            raise PstLockedError("잠김")

        def on_failure(self, ctx: BatchContext, exc: Exception) -> None:
            # 실제 PST 작업처럼 롤백 뒤 실패 기록에서 원천을 대기로 바꾼다.
            ctx.conn.execute("UPDATE source SET status='pending_locked'")

    class Handler:
        def __init__(self, kind: str) -> None:
            self.kind = kind

        def run_batch(self, ctx: BatchContext, cursor: object) -> BatchResult:
            calls.append(self.kind)
            return BatchResult(None, 1, True, 1)

    def factory(*_: object) -> dict[str, object]:
        return {PST_CAPTURE: Locked(), **{kind: Handler(kind) for kind in PIPELINE}}

    sid = store.writer.execute("SELECT id FROM source").fetchone()[0]
    bid = enqueue(
        store, "initial", steps=[(PST_CAPTURE, {"source_id": sid}), *((kind, {}) for kind in PIPELINE)]
    )
    worker = BuildWorker(settings, factory=factory)  # type: ignore[arg-type]
    assert worker.run_next(store)
    # 잠긴 PST 하나 때문에 초기 적재 전체가 실패하지 않는다.
    assert store.writer.execute("SELECT state FROM build WHERE id=?", (bid,)).fetchone()[0] == "done"
    assert calls == list(PIPELINE)
    result = store.writer.execute(
        "SELECT result FROM build_step WHERE build_id=? AND kind=?", (bid, PST_CAPTURE)
    ).fetchone()[0]
    assert json.loads(result) == {"path": "locked"}
    assert store.writer.execute("SELECT status FROM source").fetchone()[0] == "pending_locked"
    store.close()


def test_initial_reads_first_batch_then_waves_then_rest(tmp_path: Path) -> None:
    from mailmgr.app.build.api import build_status
    from mailmgr.app.build.worker import PIPELINE, WAVE_PIPELINE, WAVE_SIZES, BuildWorker, enqueue
    from mailmgr.features.ingestion.com_job import COM_CAPTURE
    from mailmgr.features.ingestion.first_batch import FIRST_BATCH
    from mailmgr.features.ingestion.pst_job import PST_CAPTURE

    settings = Settings(data_dir=tmp_path)
    store = open_store(tmp_path)
    with store.batch() as conn:
        conn.execute("INSERT INTO source (kind, path, display_name) VALUES ('pst','a.pst','A')")
        conn.execute("INSERT INTO source (kind, store_record_key, display_name) VALUES ('outlook','S','나')")
        outlook = conn.execute("SELECT id FROM source WHERE kind='outlook'").fetchone()[0]
        conn.execute(
            "INSERT INTO folder (source_id, path, folder_key, watched) VALUES (?, 'in', 'E', 1)", (outlook,)
        )
    calls: list[tuple[str, dict[str, object]]] = []
    phases: list[str] = []

    class Handler:
        def __init__(self, kind: str) -> None:
            self.kind = kind

        def run_batch(self, ctx: BatchContext, cursor: object) -> BatchResult:
            calls.append((self.kind, dict(ctx.params)))
            if self.kind in {PST_CAPTURE, COM_CAPTURE}:
                phases.append(build_status(store, bid)["phase"])
            return BatchResult(None, 1, True, 1)

    kinds = [FIRST_BATCH, PST_CAPTURE, COM_CAPTURE, *PIPELINE]
    bid = enqueue(store, "initial")
    worker = BuildWorker(settings, factory=lambda *_: {kind: Handler(kind) for kind in kinds})  # type: ignore[arg-type]
    while worker.run_next(store):
        pass
    # 원본 전체를 기다리지 않고 최신 첫 배치만 먼저 읽어 검색을 연 뒤, 나머지 원본을 읽는다(2026-11-30).
    assert [kind for kind, _ in calls] == [FIRST_BATCH, *WAVE_PIPELINE, PST_CAPTURE, COM_CAPTURE]
    assert calls[0][1] == {"size": WAVE_SIZES["initial"]}
    assert calls[-1][1]["mode"] == "full"
    assert phases == ["rest", "rest"]
    status = build_status(store, bid)
    assert status["state"] == "done" and status["usable"]
    store.close()


def test_status_line_reports_current_step_and_remaining_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mailmgr.app.build import api
    from mailmgr.app.build.eta import LiveRate
    from mailmgr.app.build.worker import PIPELINE, BuildWorker, enqueue
    from mailmgr.features.ingestion.first_batch import FIRST_BATCH
    from mailmgr.features.ingestion.pst_job import PST_CAPTURE

    clock = [0.0]
    monkeypatch.setattr(api, "LIVE_RATE", LiveRate(clock=lambda: clock[0]))
    settings = Settings(data_dir=tmp_path)
    store = open_store(tmp_path)
    with store.batch() as conn:
        conn.execute("INSERT INTO source (kind, path, display_name) VALUES ('pst','a.pst','A')")
    seen: list[dict[str, object]] = []

    class First:
        kind = FIRST_BATCH

        def run_batch(self, ctx: BatchContext, cursor: object) -> BatchResult:
            seen.append(api.build_status(store, bid))
            clock[0] += 5.0
            n = int(cursor or 0) + 10
            return BatchResult(n, 10, n >= 40, remaining=40 - n)

    class Handler:
        def __init__(self, kind: str) -> None:
            self.kind = kind

        def run_batch(self, ctx: BatchContext, cursor: object) -> BatchResult:
            if self.kind == "ingestion.normalize":
                seen.append(api.build_status(store, bid))
            return BatchResult(None, 1, True, 1)

    handlers = {FIRST_BATCH: First(), PST_CAPTURE: Handler(PST_CAPTURE), **{k: Handler(k) for k in PIPELINE}}
    bid = enqueue(store, "initial")
    worker = BuildWorker(settings, factory=lambda *_: handlers)  # type: ignore[arg-type]
    while worker.run_next(store):
        pass
    first, third, wave = seen[0], seen[2], seen[-1]
    assert first["phase"] == "first_batch" and first["now"]["kind"] == FIRST_BATCH  # type: ignore[index]
    assert first["now"]["eta_seconds"] is None  # type: ignore[index]  # 표본이 하나뿐이면 재지 않는다
    # 10통에 5초 → 남은 20통은 약 10초. 검색 시작까지는 여기에 물결 하나(기준 속도 2초 × 200통)를 더한다.
    assert third["now"] == {  # type: ignore[comparison-overlap]
        "kind": FIRST_BATCH,
        "done": 20,
        "total": 40,
        "source_name": None,
        "eta_seconds": 10,
    }
    assert third["ready_eta_seconds"] == 10 + 400
    assert wave["phase"] == "wave" and wave["now"]["kind"] == "ingestion.normalize"  # type: ignore[index]
    assert isinstance(wave["ready_eta_seconds"], int)
    done = api.build_status(store, bid)
    assert done["now"] is None and done["ready_eta_seconds"] is None
    store.close()


def test_pause_request_is_visible_until_resume(tmp_path: Path) -> None:
    from mailmgr.app.build.worker import BuildWorker

    worker = BuildWorker(Settings(data_dir=tmp_path))
    assert not worker.pausing(1)
    # 묶음 경계까지 걸리는 동안 화면이 "일시정지하는 중"을 보이도록 요청 상태를 알려 준다.
    worker.pause(1)
    assert worker.pausing(1) and not worker.pausing(2)
    worker.clear_pause(1)
    assert not worker.pausing(1)


def test_successful_ollama_test_rewarms_query_rewrite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 서버를 켠 뒤 마법사에서 연결 시험에 성공해도 질의 변환이 "설정 안 됨"으로 남던 문제
    # (2026-11-26 파일럿 e2e).
    from mailmgr.app.build import api
    from mailmgr.app.search_runtime import SearchRuntime
    from mailmgr.core.llm import MemoryCredentialStore

    creds = MemoryCredentialStore()
    monkeypatch.setattr(api, "WindowsCredentialStore", lambda: creds)
    results = iter([False, True])

    class Gateway:
        credentials = creds

        async def atest_endpoint(self, *args: object, **kwargs: object) -> tuple[bool, float, str]:
            return next(results), 0.1, "ok"

    warmed: list[int] = []
    monkeypatch.setattr(api, "gateway", lambda _: Gateway())
    monkeypatch.setattr(SearchRuntime, "warm_rewrite", lambda self: warmed.append(1))
    with TestClient(create_app(Settings(data_dir=tmp_path)), base_url="http://127.0.0.1:8765") as client:
        assert client.post("/api/llm/endpoints/ollama/test", json={"model": "m"}).json()["ok"] is False
        assert warmed == []
        assert client.post("/api/llm/endpoints/ollama/test", json={"model": "m"}).json()["ok"] is True
        assert warmed == [1]


def test_stopping_a_trial_returns_the_model_test_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """시험 중지는 진행 중인 모델 요청을 끊고 바로 돌아온다(초기 구축 설계 "시험 중지와 시간 상한")."""
    import asyncio
    import threading
    import time

    from langchain_core.language_models.fake_chat_models import GenericFakeChatModel

    from mailmgr.app.build import api
    from mailmgr.core.llm import LlmGateway, MemoryCredentialStore

    class SlowChat(GenericFakeChatModel):
        cancelled: bool = False

        async def _agenerate(self, *args: object, **kwargs: object):  # type: ignore[no-untyped-def]
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                self.cancelled = True
                raise
            raise AssertionError("끊기지 않았다")

    chat = SlowChat(messages=iter([]))
    monkeypatch.setattr(api, "gateway", lambda _: LlmGateway(MemoryCredentialStore(), lambda *_: chat))
    with TestClient(create_app(Settings(data_dir=tmp_path)), base_url="http://127.0.0.1:8765") as client:
        result: dict[str, object] = {}

        def run() -> None:
            started = time.perf_counter()
            body = client.post(
                "/api/llm/endpoints/ollama/test", json={"model": "big", "test_id": "t1"}
            ).json()
            result.update(body, took=time.perf_counter() - started)

        worker = threading.Thread(target=run)
        worker.start()
        time.sleep(0.5)
        client.delete("/api/llm/tests/t1")
        worker.join(10)
        assert result["ok"] is False and result["detail"] == "중지함"
        assert float(str(result["took"])) < 5 and chat.cancelled


def test_relink_runs_before_triage(tmp_path: Path) -> None:
    """초기화 뒤 직접 고친 결정은 등재 판정이 그 메일을 보기 전에 붙는다(가져오기 초기화 설계)."""
    from mailmgr.app.build.worker import BuildWorker, enqueue

    store = open_store(tmp_path)
    with store.batch() as conn:
        conn.execute("INSERT INTO reset_mail_key(old_mail_id,message_id) VALUES (1,'<a@x>')")
        conn.execute(
            "INSERT INTO reset_carry(kind,old_mail_id,payload)"
            " VALUES ('override',1,'{\"state\":\"excluded\"}')"
        )
        conn.execute("INSERT INTO mail(id,subject,internet_message_id,created_at) VALUES (9,'s','<a@x>','t')")
    seen: list[object] = []

    class Handler:
        def __init__(self, kind: str) -> None:
            self.kind = kind

        def run_batch(self, ctx: BatchContext, cursor: object) -> BatchResult:
            if self.kind == "triage.classify":
                seen.append(
                    ctx.conn.execute("SELECT state FROM triage_override WHERE mail_id=9").fetchone()[0]
                )
            return BatchResult(None, 1, True, 1)

    enqueue(store, "rules")
    kinds = ["triage.classify", "ingestion.okf_render", "search.index"]
    worker = BuildWorker(Settings(data_dir=tmp_path), factory=lambda *_: {k: Handler(k) for k in kinds})  # type: ignore[arg-type]
    while worker.run_next(store):
        pass
    assert seen == ["excluded"]
    store.close()


def _ai_steps(store: Store, bid: int) -> list[tuple[str, dict[str, object]]]:
    return [
        (str(r[0]), json.loads(r[1]))
        for r in store.writer.execute(
            "SELECT kind,params FROM build_step WHERE build_id=? AND kind LIKE 'interpretation.%'"
            " ORDER BY seq",
            (bid,),
        )
    ]


def test_ai_now_sync_passes_ignore_window(tmp_path: Path) -> None:
    """지금 AI 정리: 지금 동기화 빌드의 AI 정리 단계가 시간대를 무시한다(가져오기 초기화 설계 2절)."""
    from mailmgr.app.build.worker import PIPELINE, BuildWorker, enqueue

    store = open_store(tmp_path)

    class Handler:
        def run_batch(self, ctx: BatchContext, cursor: object) -> BatchResult:
            return BatchResult(None, 1, True, 1)

    worker = BuildWorker(Settings(data_dir=tmp_path), factory=lambda *_: {k: Handler() for k in PIPELINE})  # type: ignore[arg-type]
    now = enqueue(store, "sync", params={"ai_now": True})
    assert now is not None
    while worker.run_next(store):
        pass
    plain = enqueue(store, "sync")
    assert plain is not None and plain != now
    while worker.run_next(store):
        pass
    assert _ai_steps(store, now) == [
        ("interpretation.recent", {"ignore_window": True}),
        ("interpretation.signatures", {"ignore_window": True}),
        ("interpretation.person_cards", {"ignore_window": True}),
    ]
    assert _ai_steps(store, plain) == [
        ("interpretation.recent", {}),
        ("interpretation.signatures", {}),
        ("interpretation.person_cards", {}),
    ]
    store.close()


def test_ai_now_upgrades_queued_sync(tmp_path: Path) -> None:
    from mailmgr.app.build.worker import enqueue

    store = open_store(tmp_path)
    first = enqueue(store, "sync")
    assert enqueue(store, "sync", params={"ai_now": True}) == first
    params = json.loads(store.writer.execute("SELECT params FROM build WHERE id=?", (first,)).fetchone()[0])
    assert params["ai_now"] is True
    store.close()


def test_ai_now_behind_running_build_is_kept(tmp_path: Path) -> None:
    from mailmgr.app.build.worker import enqueue

    store = open_store(tmp_path)
    first = enqueue(store, "sync")
    with store.batch() as conn:
        conn.execute("UPDATE build SET state='running' WHERE id=?", (first,))
        conn.execute(
            "INSERT INTO build_step(build_id,seq,kind,params) VALUES (?,99,'interpretation.recent','{}')",
            (first,),
        )
    second = enqueue(store, "sync", params={"ai_now": True})
    assert second is not None and second != first
    assert store.writer.execute("SELECT state FROM build WHERE id=?", (second,)).fetchone()[0] == "queued"
    store.close()


def test_runs_api_ai_now(tmp_path: Path) -> None:
    from mailmgr.app.build.worker import BuildWorker

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(BuildWorker, "start", lambda self: None)
        app = create_app(Settings(data_dir=tmp_path))
        with TestClient(app, base_url="http://127.0.0.1:8765") as client:
            assert client.post("/api/runs/hourly", json={"ai_now": True}).status_code == 400
            bid = client.post("/api/runs/sync", json={"ai_now": True}).json()["id"]
            assert client.post("/api/runs/sync").status_code == 200  # 정기 실행 CLI는 본문 없이 부른다
        store = app.state.store
        params = json.loads(
            store.reader().execute("SELECT params FROM build WHERE id=?", (bid,)).fetchone()[0]
        )
        assert params["ai_now"] is True
