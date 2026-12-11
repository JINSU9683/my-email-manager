"""가져오기 진행·가져올 곳 API의 이벤트 루프 비차단과 집계 캐시·단일 계산(single-flight) 시험."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from mailmgr.app import server
from mailmgr.app.assembly import open_store
from mailmgr.app.build import api as build_api
from mailmgr.app.build.cache import SummaryCache
from mailmgr.app.build.worker import BuildWorker
from mailmgr.app.config import Settings
from mailmgr.app.search_runtime import SearchRuntime


def _seed_running_wave_build(data_dir: Path) -> tuple[int, int]:
    store = open_store(data_dir)
    try:
        with store.batch() as conn:
            conn.execute(
                "INSERT INTO mail(id,subject,received_at,created_at)"
                " VALUES (1,'시험 메일','2026-11-09T09:00:00Z','2026-11-09T09:00:00Z')"
            )
            params = {
                "wave_mode": True,
                "wave_size": 200,
                "waves_completed": 0,
                "wave_mail_ids": {"1": [1]},
            }
            bid = int(
                conn.execute(
                    "INSERT INTO build(kind,state,params,created_at)"
                    " VALUES ('initial','running',?,'2026-11-09T09:00:00Z')",
                    (json.dumps(params),),
                ).lastrowid
                or 0
            )
            jid = int(
                conn.execute(
                    "INSERT INTO job(kind,state,params,progress_done,progress_total,created_at,started_at)"
                    " VALUES ('ingestion.normalize','running','{}',1,10,"
                    "'2026-11-09T09:00:00Z','2026-11-09T09:00:00Z')"
                ).lastrowid
                or 0
            )
            conn.execute(
                "INSERT INTO build_step(build_id,seq,kind,params,job_id)"
                " VALUES (?,0,'ingestion.normalize',?,?)",
                (bid, json.dumps({"wave": 1}), jid),
            )
        return bid, jid
    finally:
        store.close()


@pytest.mark.timing
def test_builds_current_does_not_block_event_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """pending_pipeline_count가 1초 걸려도 다른 async API는 0.3초 안에 답한다."""
    data_dir = tmp_path / "data"
    config_dir = tmp_path / "config"
    _seed_running_wave_build(data_dir)

    entered = threading.Event()
    real_pending = build_api.pending_pipeline_count

    def slow_pending(*args: Any, **kwargs: Any) -> int:
        mail_ids = args[1] if len(args) >= 2 else kwargs.get("mail_ids")
        if mail_ids is None:
            entered.set()
            time.sleep(1.0)
        return real_pending(*args, **kwargs)

    monkeypatch.setattr(SearchRuntime, "start_warmup", lambda self: None)
    monkeypatch.setattr(BuildWorker, "start", lambda self: None)
    monkeypatch.setattr(build_api, "pending_pipeline_count", slow_pending)

    settings = Settings(data_dir=data_dir, config_dir=config_dir, web_dist=tmp_path / "no-web")
    with TestClient(server.create_app(settings), base_url="http://127.0.0.1:8765") as client:
        result: dict[str, Any] = {}

        def call_current() -> None:
            result["response"] = client.get("/api/builds/current")

        thread = threading.Thread(target=call_current)
        thread.start()
        try:
            assert entered.wait(timeout=5.0), "pending_pipeline_count가 호출되지 않았습니다"
            started = time.perf_counter()
            probe = client.get("/api/settings/interpretation-parallel")
            elapsed = time.perf_counter() - started
            assert probe.status_code == 200
            assert elapsed < 0.3, f"이벤트 루프가 {elapsed:.3f}초 막혔습니다"
        finally:
            thread.join(timeout=10.0)
        assert result["response"].status_code == 200


@pytest.mark.timing
def test_sources_does_not_block_event_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """backlog가 1초 걸려도 다른 async API는 0.3초 안에 답한다."""
    data_dir = tmp_path / "data"
    config_dir = tmp_path / "config"
    _seed_running_wave_build(data_dir)

    entered = threading.Event()
    real_backlog = build_api.backlog

    def slow_backlog(*args: Any, **kwargs: Any) -> dict[str, Any]:
        entered.set()
        time.sleep(1.0)
        return real_backlog(*args, **kwargs)

    monkeypatch.setattr(SearchRuntime, "start_warmup", lambda self: None)
    monkeypatch.setattr(BuildWorker, "start", lambda self: None)
    monkeypatch.setattr(build_api, "backlog", slow_backlog)

    settings = Settings(data_dir=data_dir, config_dir=config_dir, web_dist=tmp_path / "no-web")
    with TestClient(server.create_app(settings), base_url="http://127.0.0.1:8765") as client:
        result: dict[str, Any] = {}

        def call_sources() -> None:
            result["response"] = client.get("/api/sources")

        thread = threading.Thread(target=call_sources)
        thread.start()
        try:
            assert entered.wait(timeout=5.0), "backlog가 호출되지 않았습니다"
            started = time.perf_counter()
            probe = client.get("/api/settings/interpretation-parallel")
            elapsed = time.perf_counter() - started
            assert probe.status_code == 200
            assert elapsed < 0.3, f"이벤트 루프가 {elapsed:.3f}초 막혔습니다"
        finally:
            thread.join(timeout=10.0)
        assert result["response"].status_code == 200


def test_aggregates_cached_within_ttl_and_invalidated_on_build_state_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """기억 시간 안의 재호출은 집계를 재계산하지 않고, 빌드 상태 변경·만료 때만 다시 계산한다."""
    data_dir = tmp_path / "data"
    config_dir = tmp_path / "config"
    bid, jid = _seed_running_wave_build(data_dir)

    now = [100.0]
    counts = {"whole": 0, "wave": 0, "backlog": 0}
    real_pending = build_api.pending_pipeline_count
    real_backlog = build_api.backlog

    def counted_pending(*args: Any, **kwargs: Any) -> int:
        mail_ids = args[1] if len(args) >= 2 else kwargs.get("mail_ids")
        counts["whole" if mail_ids is None else "wave"] += 1
        return real_pending(*args, **kwargs)

    def counted_backlog(*args: Any, **kwargs: Any) -> dict[str, Any]:
        counts["backlog"] += 1
        return real_backlog(*args, **kwargs)

    monkeypatch.setattr(SearchRuntime, "start_warmup", lambda self: None)
    monkeypatch.setattr(BuildWorker, "start", lambda self: None)
    monkeypatch.setattr(build_api, "pending_pipeline_count", counted_pending)
    monkeypatch.setattr(build_api, "backlog", counted_backlog)

    settings = Settings(data_dir=data_dir, config_dir=config_dir, web_dist=tmp_path / "no-web")
    app = server.create_app(settings, build_cache_ttl=30.0, build_cache_clock=lambda: now[0])
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        first = client.get("/api/builds/current")
        assert first.status_code == 200
        assert first.json()["items"][0]["steps"][0]["progress_done"] == 1
        assert (counts["whole"], counts["wave"]) == (1, 1)

        # 진행 수처럼 싼 값은 매번 새로 읽고, 비싼 집계는 기억 시간 안에서 재계산하지 않는다.
        store = open_store(data_dir)
        try:
            with store.batch() as conn:
                conn.execute("UPDATE job SET progress_done=5 WHERE id=?", (jid,))
        finally:
            store.close()

        now[0] += 10.0
        second = client.get("/api/builds/current")
        assert second.status_code == 200
        assert second.json()["items"][0]["steps"][0]["progress_done"] == 5
        assert (counts["whole"], counts["wave"]) == (1, 1)

        assert client.get("/api/sources").status_code == 200
        assert counts["backlog"] == 1
        now[0] += 10.0
        assert client.get("/api/sources").status_code == 200
        assert counts["backlog"] == 1

        # 진행 중 빌드 상태가 바뀌면 기억 시간이 남아 있어도 바로 다시 계산한다.
        store = open_store(data_dir)
        try:
            with store.batch() as conn:
                conn.execute("UPDATE build SET state='paused' WHERE id=?", (bid,))
        finally:
            store.close()

        assert client.get("/api/builds/current").status_code == 200
        assert (counts["whole"], counts["wave"]) == (2, 2)
        assert client.get("/api/sources").status_code == 200
        assert counts["backlog"] == 2

        # 기억 시간(30초)이 지나면 상태가 같아도 다시 계산한다.
        now[0] += 30.1
        assert client.get("/api/builds/current").status_code == 200
        assert (counts["whole"], counts["wave"]) == (3, 3)
        assert client.get("/api/sources").status_code == 200
        assert counts["backlog"] == 3


def test_build_cache_can_be_disabled_via_ttl_zero(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """앱 조립에서 기억 시간을 0으로 주면 매 요청마다 다시 계산한다."""
    data_dir = tmp_path / "data"
    config_dir = tmp_path / "config"
    _seed_running_wave_build(data_dir)

    counts = {"whole": 0, "wave": 0, "backlog": 0}
    real_pending = build_api.pending_pipeline_count
    real_backlog = build_api.backlog

    def counted_pending(*args: Any, **kwargs: Any) -> int:
        mail_ids = args[1] if len(args) >= 2 else kwargs.get("mail_ids")
        counts["whole" if mail_ids is None else "wave"] += 1
        return real_pending(*args, **kwargs)

    def counted_backlog(*args: Any, **kwargs: Any) -> dict[str, Any]:
        counts["backlog"] += 1
        return real_backlog(*args, **kwargs)

    monkeypatch.setattr(SearchRuntime, "start_warmup", lambda self: None)
    monkeypatch.setattr(BuildWorker, "start", lambda self: None)
    monkeypatch.setattr(build_api, "pending_pipeline_count", counted_pending)
    monkeypatch.setattr(build_api, "backlog", counted_backlog)

    settings = Settings(data_dir=data_dir, config_dir=config_dir, web_dist=tmp_path / "no-web")
    app = server.create_app(settings, build_cache_ttl=0.0)
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        assert client.get("/api/builds/current").status_code == 200
        assert client.get("/api/builds/current").status_code == 200
        assert (counts["whole"], counts["wave"]) == (2, 2)
        assert client.get("/api/sources").status_code == 200
        assert client.get("/api/sources").status_code == 200
        assert counts["backlog"] == 2


def test_concurrent_requests_compute_aggregates_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """동시에 들어온 두 요청은 같은 집계를 한 번만 계산하고 결과를 공유한다."""
    data_dir = tmp_path / "data"
    config_dir = tmp_path / "config"
    _seed_running_wave_build(data_dir)

    pending_entered = threading.Event()
    pending_release = threading.Event()
    backlog_entered = threading.Event()
    backlog_release = threading.Event()
    counts = {"whole": 0, "wave": 0, "backlog": 0}
    lock = threading.Lock()
    real_pending = build_api.pending_pipeline_count
    real_backlog = build_api.backlog

    def gated_pending(*args: Any, **kwargs: Any) -> int:
        mail_ids = args[1] if len(args) >= 2 else kwargs.get("mail_ids")
        with lock:
            counts["whole" if mail_ids is None else "wave"] += 1
        if mail_ids is None:
            pending_entered.set()
            assert pending_release.wait(timeout=5.0)
        return real_pending(*args, **kwargs)

    def gated_backlog(*args: Any, **kwargs: Any) -> dict[str, Any]:
        with lock:
            counts["backlog"] += 1
        backlog_entered.set()
        assert backlog_release.wait(timeout=5.0)
        return real_backlog(*args, **kwargs)

    monkeypatch.setattr(SearchRuntime, "start_warmup", lambda self: None)
    monkeypatch.setattr(BuildWorker, "start", lambda self: None)
    monkeypatch.setattr(build_api, "pending_pipeline_count", gated_pending)
    monkeypatch.setattr(build_api, "backlog", gated_backlog)

    settings = Settings(data_dir=data_dir, config_dir=config_dir, web_dist=tmp_path / "no-web")
    with TestClient(server.create_app(settings), base_url="http://127.0.0.1:8765") as client:
        current_responses: list[Any] = [None, None]

        def fetch_current(idx: int) -> None:
            current_responses[idx] = client.get("/api/builds/current")

        threads = [threading.Thread(target=fetch_current, args=(i,)) for i in range(2)]
        for t in threads:
            t.start()
        try:
            assert pending_entered.wait(timeout=5.0)
            time.sleep(0.15)
            pending_release.set()
        finally:
            pending_release.set()
            for t in threads:
                t.join(timeout=10.0)
        assert all(r is not None and r.status_code == 200 for r in current_responses)
        assert (
            current_responses[0].json()["items"][0]["remaining_mails"]
            == (current_responses[1].json()["items"][0]["remaining_mails"])
        )
        assert (counts["whole"], counts["wave"]) == (1, 1)

        source_responses: list[Any] = [None, None]

        def fetch_sources(idx: int) -> None:
            source_responses[idx] = client.get("/api/sources")

        threads = [threading.Thread(target=fetch_sources, args=(i,)) for i in range(2)]
        for t in threads:
            t.start()
        try:
            assert backlog_entered.wait(timeout=5.0)
            time.sleep(0.15)
            backlog_release.set()
        finally:
            backlog_release.set()
            for t in threads:
                t.join(timeout=10.0)
        assert all(r is not None and r.status_code == 200 for r in source_responses)
        assert source_responses[0].json()["interpretation"] == source_responses[1].json()["interpretation"]
        assert counts["backlog"] == 1


def test_summary_cache_single_flight_and_stamp_isolation() -> None:
    """SummaryCache는 동시 호출을 한 번만 계산하고, 계산 중 스탬프가 바뀌면 옛 결과를 캐시에 쓰지 않는다."""
    now = [0.0]
    cache = SummaryCache(ttl=30.0, clock=lambda: now[0])

    entered = threading.Event()
    release = threading.Event()
    calls = 0

    def compute_old() -> dict[str, int]:
        nonlocal calls
        calls += 1
        entered.set()
        assert release.wait(timeout=5.0)
        return {"n": 1}

    results: list[dict[str, int]] = []
    t1 = threading.Thread(target=lambda: results.append(cache.get_or_compute("s1", "k", compute_old)))
    t2 = threading.Thread(target=lambda: results.append(cache.get_or_compute("s1", "k", compute_old)))
    t1.start()
    assert entered.wait(timeout=5.0)
    t2.start()

    # 계산 도중 새 스탬프 요청이 오면 옛 계산을 기다리지 않고 새 결과를 계산·저장한다.
    fresh = cache.get_or_compute("s2", "k", lambda: {"n": 2})
    assert fresh == {"n": 2}
    release.set()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)

    assert calls == 1
    assert results == [{"n": 1}, {"n": 1}]
    # 옛 계산이 끝난 뒤에도 새 스탬프 캐시는 덮어쓰이지 않는다.
    assert cache.get_or_compute("s2", "k", lambda: {"n": 999}) == {"n": 2}
