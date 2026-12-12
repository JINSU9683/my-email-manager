"""가져오기 진행·가져올 곳·실패 항목 API의 이벤트 루프 비차단과 집계 캐시·단일 계산(single-flight) 시험."""

from __future__ import annotations

import json
import threading
import time
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from mailmgr.app import server
from mailmgr.app.assembly import open_store
from mailmgr.app.build import api as build_api
from mailmgr.app.build.cache import DataVersionProbe, SummaryCache
from mailmgr.app.build.worker import BuildWorker
from mailmgr.app.config import Settings
from mailmgr.app.search_runtime import SearchRuntime


def _settled_sources(client: TestClient) -> Any:
    """커밋 뒤에는 직전 대기 수를 먼저 보인다. 뒤에서 다시 센 값이 나온 응답을 기다려 돌려준다."""
    deadline = time.monotonic() + 10.0
    while True:
        response = client.get("/api/sources")
        assert response.status_code == 200
        if not response.json()["interpretation_stale"]:
            return response
        assert time.monotonic() < deadline, "대기 수를 다시 세지 않았습니다"
        time.sleep(0.02)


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


@pytest.mark.timing
def test_failures_does_not_block_event_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """pending_pipeline_count가 1초 걸려도 물결 빌드의 /failures 동안 다른 async API는 0.3초 안에 답한다."""
    data_dir = tmp_path / "data"
    config_dir = tmp_path / "config"
    bid, _ = _seed_running_wave_build(data_dir)

    ready = threading.Event()
    real_pending = build_api.pending_pipeline_count

    def slow_pending(*args: Any, **kwargs: Any) -> int:
        mail_ids = args[1] if len(args) >= 2 else kwargs.get("mail_ids")
        if mail_ids is None:
            ready.set()
            time.sleep(1.0)
        return real_pending(*args, **kwargs)

    monkeypatch.setattr(SearchRuntime, "start_warmup", lambda self: None)
    monkeypatch.setattr(BuildWorker, "start", lambda self: None)
    monkeypatch.setattr(build_api, "pending_pipeline_count", slow_pending)

    settings = Settings(data_dir=data_dir, config_dir=config_dir, web_dist=tmp_path / "no-web")
    with TestClient(server.create_app(settings), base_url="http://127.0.0.1:8765") as client:
        result: dict[str, Any] = {}

        def call_failures() -> None:
            try:
                result["response"] = client.get(f"/api/builds/{bid}/failures")
            finally:
                ready.set()

        thread = threading.Thread(target=call_failures)
        thread.start()
        try:
            assert ready.wait(timeout=5.0), "/failures 요청이 진행되지 않았습니다"
            started = time.perf_counter()
            probe = client.get("/api/settings/interpretation-parallel")
            elapsed = time.perf_counter() - started
            assert probe.status_code == 200
            assert elapsed < 0.3, f"이벤트 루프가 {elapsed:.3f}초 막혔습니다"
        finally:
            thread.join(timeout=10.0)
        assert result["response"].status_code == 200
        assert result["response"].json() == {"items": []}


@pytest.mark.timing
def test_failures_read_runs_off_event_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """/failures의 스냅샷 조회 자체가 1초 걸려도 요청 스레드에서 돌아 다른 async API는 0.3초 안에 답한다."""
    data_dir = tmp_path / "data"
    config_dir = tmp_path / "config"
    bid, _ = _seed_running_wave_build(data_dir)

    entered = threading.Event()
    real_snapshot = build_api._read_snapshot

    def slow_snapshot(*args: Any, **kwargs: Any) -> Any:
        entered.set()
        time.sleep(1.0)
        return real_snapshot(*args, **kwargs)

    monkeypatch.setattr(SearchRuntime, "start_warmup", lambda self: None)
    monkeypatch.setattr(BuildWorker, "start", lambda self: None)
    monkeypatch.setattr(build_api, "_read_snapshot", slow_snapshot)

    settings = Settings(data_dir=data_dir, config_dir=config_dir, web_dist=tmp_path / "no-web")
    with TestClient(server.create_app(settings), base_url="http://127.0.0.1:8765") as client:
        result: dict[str, Any] = {}

        def call_failures() -> None:
            result["response"] = client.get(f"/api/builds/{bid}/failures")

        thread = threading.Thread(target=call_failures)
        thread.start()
        try:
            assert entered.wait(timeout=5.0), "_read_snapshot이 호출되지 않았습니다"
            started = time.perf_counter()
            probe = client.get("/api/settings/interpretation-parallel")
            elapsed = time.perf_counter() - started
            assert probe.status_code == 200
            assert elapsed < 0.3, f"이벤트 루프가 {elapsed:.3f}초 막혔습니다"
        finally:
            thread.join(timeout=10.0)
        assert result["response"].status_code == 200
        assert result["response"].json() == {"items": []}


def test_failures_and_retry_do_not_call_pending_pipeline_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """실패 항목 조회와 재시도는 build_status와 pending_pipeline_count를 부르지 않는다."""
    data_dir = tmp_path / "data"
    config_dir = tmp_path / "config"
    bid, jid = _seed_running_wave_build(data_dir)
    store = open_store(data_dir)
    try:
        with store.batch() as conn:
            conn.execute(
                "INSERT INTO job_failure(job_id,stage,item_ref,error,last_at)"
                " VALUES (?,'normalize','mail:1','err','2026-11-09T09:05:00Z')",
                (jid,),
            )
    finally:
        store.close()

    calls = {"pending": 0, "status": 0}
    real_pending = build_api.pending_pipeline_count
    real_status = build_api.build_status

    def counted_pending(*args: Any, **kwargs: Any) -> int:
        calls["pending"] += 1
        return real_pending(*args, **kwargs)

    def counted_status(*args: Any, **kwargs: Any) -> dict[str, Any]:
        calls["status"] += 1
        return real_status(*args, **kwargs)

    monkeypatch.setattr(SearchRuntime, "start_warmup", lambda self: None)
    monkeypatch.setattr(BuildWorker, "start", lambda self: None)
    monkeypatch.setattr(build_api, "pending_pipeline_count", counted_pending)
    monkeypatch.setattr(build_api, "build_status", counted_status)

    settings = Settings(data_dir=data_dir, config_dir=config_dir, web_dist=tmp_path / "no-web")
    with TestClient(server.create_app(settings), base_url="http://127.0.0.1:8765") as client:
        res = client.get(f"/api/builds/{bid}/failures")
        assert res.status_code == 200
        items = res.json()["items"]
        assert len(items) == 1
        assert items[0]["item_ref"] == "mail:1"
        assert items[0]["label"] == "시험 메일"
        assert items[0]["kind"] == "ingestion.normalize"
        assert items[0]["error"] == "항목을 처리하지 못했습니다. 다시 시도하세요."

        assert client.get("/api/builds/9999/failures").status_code == 404
        assert client.post(f"/api/builds/{bid}/retry", json={}).status_code == 409
        assert client.post("/api/builds/9999/retry", json={}).status_code == 404

        store = open_store(data_dir)
        try:
            with store.batch() as conn:
                conn.execute("UPDATE build SET state='done' WHERE id=?", (bid,))
        finally:
            store.close()

        retried = client.post(f"/api/builds/{bid}/retry", json={})
        assert retried.status_code == 200
        assert retried.json()["id"] != bid

        store = open_store(data_dir)
        try:
            with store.batch() as conn:
                conn.execute("UPDATE build SET state='cancelled' WHERE id=?", (bid,))
        finally:
            store.close()

        cancelled = client.get(f"/api/builds/{bid}/failures")
        assert cancelled.status_code == 200
        assert cancelled.json() == {"items": []}
        assert client.post(f"/api/builds/{bid}/retry", json={}).status_code == 409

    assert calls == {"pending": 0, "status": 0}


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

        # 서버를 켤 때 미리 센 1회와 위 커밋 뒤 다시 센 1회가 들어 있으므로 지금 횟수를 기준으로 본다.
        _settled_sources(client)
        counted = counts["backlog"]
        now[0] += 10.0
        assert client.get("/api/sources").status_code == 200
        assert counts["backlog"] == counted

        # 진행 중 빌드 상태가 바뀌면 기억 시간이 남아 있어도 바로 다시 계산한다.
        store = open_store(data_dir)
        try:
            with store.batch() as conn:
                conn.execute("UPDATE build SET state='paused' WHERE id=?", (bid,))
        finally:
            store.close()

        assert client.get("/api/builds/current").status_code == 200
        assert (counts["whole"], counts["wave"]) == (2, 2)
        _settled_sources(client)
        assert counts["backlog"] == counted + 1

        # 기억 시간(30초)이 지나면 pending_pipeline_count는 다시 계산하지만,
        # backlog는 DB 커밋(PRAGMA data_version)이 없으므로 다시 계산하지 않는다.
        now[0] += 30.1
        assert client.get("/api/builds/current").status_code == 200
        assert (counts["whole"], counts["wave"]) == (3, 3)
        assert client.get("/api/sources").status_code == 200
        assert counts["backlog"] == counted + 1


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


def test_sources_backlog_invalidated_by_db_commits_and_config_not_ttl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """backlog는 DB 커밋(PRAGMA data_version)이나 설정 변경 때만 다시 세고, 변경 없으면 재계산하지 않는다."""
    from datetime import date

    from mailmgr.app import interpretation as interp_app
    from mailmgr.core.config.profile import Profile, save_profile
    from mailmgr.core.config.start_date import save_start_date
    from mailmgr.features.ingestion.normalize import NORMALIZER_VERSION

    data_dir = tmp_path / "data"
    config_dir = tmp_path / "config"
    with closing(open_store(data_dir, config_dir)) as store, store.batch() as conn:
        conn.execute(
            "INSERT INTO mail(id,subject,received_at,created_at)"
            " VALUES (1,'시험 1','2026-11-09T09:00:00Z','2026-11-09T09:00:00Z')"
        )
        conn.execute(
            "INSERT INTO mail_body(mail_id,body_source,new_body_md,normalizer_version,signature_md)"
            " VALUES (1,'html','본문 내용입니다.',?,'')",
            (NORMALIZER_VERSION,),
        )
        conn.execute(
            "INSERT INTO thread(id,conversation_key,title,first_at,last_at)"
            " VALUES (1,'k1','스레드 1','2026-11-09T09:00:00Z','2026-11-09T09:00:00Z')"
        )
        conn.execute(
            "INSERT INTO thread_member(mail_id,thread_id,parent_mail_id,link_basis,depth)"
            " VALUES (1,1,NULL,'root',0)"
        )
        conn.execute(
            "INSERT INTO triage_result(mail_id,state,decided_by,decided_at)"
            " VALUES (1,'indexed','rule','2026-11-09T09:00:00Z')"
        )
        conn.execute(
            "INSERT INTO build(kind,state,params,created_at)"
            " VALUES ('nightly','done','{}','2026-11-09T09:00:00Z')"
        )
        conn.execute(
            "INSERT INTO build_step(build_id,seq,kind,params,result)"
            " VALUES (1,0,'interpretation.recent','{}',?)",
            (json.dumps({"processed_mails": 10, "elapsed_seconds": 60.0}),),
        )

    now = [100.0]
    pending_work_calls = 0
    real_pending_work = interp_app.pending_work

    def counted_pending_work(*args: Any, **kwargs: Any) -> Any:
        nonlocal pending_work_calls
        pending_work_calls += 1
        return real_pending_work(*args, **kwargs)

    monkeypatch.setattr(SearchRuntime, "start_warmup", lambda self: None)
    monkeypatch.setattr(BuildWorker, "start", lambda self: None)
    monkeypatch.setattr(interp_app, "pending_work", counted_pending_work)

    settings = Settings(data_dir=data_dir, config_dir=config_dir, web_dist=tmp_path / "no-web")
    app = server.create_app(settings, build_cache_ttl=30.0, build_cache_clock=lambda: now[0])
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        # (a) 변경 없이 두 번(심지어 30초 TTL을 훌쩍 넘겨서도) 부르면 두 번째는 pending_work를 부르지 않는다.
        r1 = client.get("/api/sources")
        assert r1.status_code == 200
        assert pending_work_calls == 1
        assert r1.json()["interpretation"]["remaining_mails"] == 1

        now[0] += 300.0
        r2 = client.get("/api/sources")
        assert r2.status_code == 200
        assert r2.json() == r1.json()
        assert pending_work_calls == 1

        # (d) 응답 값은 직접 backlog()를 부른 것과 같다.
        with closing(open_store(data_dir, config_dir)) as check_store:
            direct = interp_app.backlog(check_store.writer, check_store.config)
        assert r2.json()["interpretation"] == direct
        # 직접 호출이 늘린 1회는 기준선에서 뺀다.
        baseline = pending_work_calls

        # (b-1) 다른 연결이 메일 해석을 커밋하면 다음 호출은 다시 센다.
        with closing(open_store(data_dir, config_dir)) as ext, ext.batch() as conn:
            conn.execute(
                "INSERT INTO mail_interpretation(mail_id,status,summary,summary_method,input_hash)"
                " VALUES (1,'done','요약','body','h1')"
            )
        _settled_sources(client)
        assert pending_work_calls == baseline + 1

        # (b-2) 다른 연결이 스레드 카드를 커밋하면 다음 호출은 다시 센다.
        with closing(open_store(data_dir, config_dir)) as ext, ext.batch() as conn:
            conn.execute(
                "INSERT INTO thread_card(thread_id,status,method,summary,state,state_quote,"
                "input_hash,format,mail_count,truncated,dropped,created_at,detail,detail_hash)"
                " VALUES (1,'done','rule','요약','resolved','','hc',1,1,0,0,'2026-11-09T09:00:00Z','','')"
            )
        _settled_sources(client)
        assert pending_work_calls == baseline + 2

        # (b-3) 다른 연결이 새 메일을 커밋하면 다음 호출은 다시 센다.
        with closing(open_store(data_dir, config_dir)) as ext, ext.batch() as conn:
            conn.execute(
                "INSERT INTO mail(id,subject,received_at,created_at)"
                " VALUES (2,'시험 2','2026-11-10T09:00:00Z','2026-11-10T09:00:00Z')"
            )
            conn.execute(
                "INSERT INTO mail_body(mail_id,body_source,new_body_md,normalizer_version,signature_md)"
                " VALUES (2,'html','둘째 메일 본문',?,'')",
                (NORMALIZER_VERSION,),
            )
            conn.execute(
                "INSERT INTO triage_result(mail_id,state,decided_by,decided_at)"
                " VALUES (2,'indexed','rule','2026-11-10T09:00:00Z')"
            )
        r_new = _settled_sources(client)
        assert pending_work_calls == baseline + 3
        assert r_new.json()["interpretation"]["remaining_mails"] == 2

        # (b-4) 다른 연결이 등재 상태를 커밋하면 다음 호출은 다시 센다.
        with closing(open_store(data_dir, config_dir)) as ext, ext.batch() as conn:
            conn.execute(
                "INSERT INTO triage_override(mail_id,state,created_at)"
                " VALUES (2,'excluded','2026-11-10T09:01:00Z')"
            )
        r_excl = _settled_sources(client)
        assert pending_work_calls == baseline + 4
        assert r_excl.json()["interpretation"]["remaining_mails"] == 1

        # (c-1) 시작일(cutoff) 변경 -> 다시 센다.
        save_start_date(app.state.store.config, date(2026, 12, 1))
        r_cut = client.get("/api/sources")
        assert r_cut.status_code == 200
        assert pending_work_calls == baseline + 5
        assert r_cut.json()["interpretation"]["remaining_mails"] == 0

        # (c-2) 정리 시간대(schedule) 변경 -> 다시 센다.
        app.state.store.config.set(
            build_api.WINDOW_KEY,
            {"weekday": {"start": "18:00", "end": "08:00"}, "weekend": {"start": "09:00", "end": "18:00"}},
        )
        assert client.get("/api/sources").status_code == 200
        assert pending_work_calls == baseline + 6

        # (c-3) 사용자 프로필 주소 변경 -> 다시 센다.
        save_profile(app.state.store.config, Profile(names=("홍길동",), addresses=("me@co.kr",)))
        r_prof = client.get("/api/sources")
        assert r_prof.status_code == 200
        assert pending_work_calls == baseline + 7

        # (d) 마지막 상태에서도 응답 값이 직접 backlog()와 똑같다.
        with closing(open_store(data_dir, config_dir)) as check_store:
            direct_final = interp_app.backlog(check_store.writer, check_store.config)
        assert r_prof.json()["interpretation"] == direct_final
        # 변경 없이 다시 부르면 또 캐시 적중.
        now[0] += 600.0
        assert client.get("/api/sources").status_code == 200
        assert pending_work_calls == baseline + 8  # direct_final 호출 1회만 증가, /api/sources는 0회 증가


def test_data_version_probe_detects_external_commits_and_closes_cleanly(tmp_path: Path) -> None:
    """DataVersionProbe는 쓰기 없는 동안 같은 값을 유지하고 다른 연결의 커밋마다 값이 바뀐다."""
    with closing(open_store(tmp_path)) as store:
        probe = DataVersionProbe(store.db_path)
        try:
            v0 = probe.version()
            assert probe.version() == v0
            with store.batch() as conn:
                conn.execute(
                    "INSERT INTO mail(id,subject,received_at,created_at)"
                    " VALUES (1,'시험','2026-11-09T09:00:00Z','2026-11-09T09:00:00Z')"
                )
            v1 = probe.version()
            assert v1 != v0
            assert probe.version() == v1
        finally:
            probe.close()
