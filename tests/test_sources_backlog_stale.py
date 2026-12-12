"""AI 정리 대기 수(`/api/sources`)의 직전 값 먼저 보이기: 뒤 계산·무효화·종료·서버 시작 미리 계산 시험."""

from __future__ import annotations

import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import closing
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from mailmgr.app import server
from mailmgr.app.assembly import open_store
from mailmgr.app.build import api as build_api
from mailmgr.app.build.cache import StaleCache
from mailmgr.app.build.worker import BuildWorker
from mailmgr.app.config import Settings
from mailmgr.app.search_runtime import SearchRuntime
from mailmgr.core.config.start_date import save_start_date

WAIT = 5.0


@pytest.fixture
def cache() -> Iterator[StaleCache]:
    value = StaleCache()
    yield value
    value.close()


def _until(check: Callable[[], bool]) -> None:
    deadline = time.monotonic() + WAIT
    while not check():
        assert time.monotonic() < deadline, "기다리던 상태가 되지 않았습니다"
        time.sleep(0.01)


class Gate:
    """열어 줄 때까지 끝나지 않는 가짜 계산. 부른 순서대로 1, 2, 3…을 돌려준다."""

    def __init__(self, *, opened: bool = False) -> None:
        self.calls = 0
        self.entered = threading.Semaphore(0)
        self.release = threading.Event()
        self.lock = threading.Lock()
        if opened:
            self.release.set()

    def __call__(self) -> dict[str, int]:
        with self.lock:
            self.calls += 1
            number = self.calls
        self.entered.release()
        assert self.release.wait(timeout=WAIT)
        return {"n": number}


# ---------------------------------------------------------------- 캐시


def test_stale_cache_returns_previous_value_and_refreshes_once(cache: StaleCache) -> None:
    gate = Gate(opened=True)
    assert cache.get("s", 1, gate) == ({"n": 1}, False)
    assert cache.get("s", 1, gate) == ({"n": 1}, False)
    assert gate.calls == 1

    gate.release.clear()
    # 버전이 계속 바뀌어도(가져오기 중 커밋) 직전 값을 바로 주고 뒤 계산은 하나만 돈다.
    for version in range(2, 7):
        assert cache.get("s", version, gate) == ({"n": 1}, True)
    assert gate.entered.acquire(timeout=WAIT)
    assert gate.entered.acquire(timeout=WAIT)
    assert gate.calls == 2
    gate.release.set()

    # 뒤 계산은 시작할 때 본 버전(2)의 값이다. 같은 버전이면 새 값으로 확정된다.
    _until(lambda: cache.get("s", 2, gate) == ({"n": 2}, False))
    assert gate.calls == 2


def test_stale_cache_returned_value_is_a_copy(cache: StaleCache) -> None:
    value, _ = cache.get("s", 1, lambda: {"n": 1})
    value["n"] = 99
    assert cache.get("s", 1, lambda: {"n": 2}) == ({"n": 1}, False)


def test_stale_cache_waits_without_value_and_shares_one_computation(cache: StaleCache) -> None:
    gate = Gate()
    results: list[tuple[dict[str, int], bool]] = []
    threads = [
        threading.Thread(target=lambda: results.append(cache.get("s", 1, gate)), daemon=True)
        for _ in range(3)
    ]
    for thread in threads:
        thread.start()
    assert gate.entered.acquire(timeout=WAIT)
    time.sleep(0.1)
    assert results == []
    gate.release.set()
    for thread in threads:
        thread.join(timeout=WAIT)
    assert results == [({"n": 1}, False)] * 3
    assert gate.calls == 1


def test_stale_cache_refreshes_after_joining_older_computation(cache: StaleCache) -> None:
    """미리 계산하는 동안 커밋이 있었으면 그 값을 먼저 주고 바로 다시 계산한다."""
    gate = Gate()
    cache.prepare("s", 1, gate)
    assert gate.entered.acquire(timeout=WAIT)
    results: list[tuple[dict[str, int], bool]] = []
    thread = threading.Thread(target=lambda: results.append(cache.get("s", 2, gate)), daemon=True)
    thread.start()
    time.sleep(0.1)
    gate.release.set()
    thread.join(timeout=WAIT)
    assert results == [({"n": 1}, True)]
    _until(lambda: not cache.refreshing)
    assert cache.get("s", 2, gate) == ({"n": 2}, False)
    assert gate.calls == 2


def test_stale_cache_never_returns_value_of_other_scope(cache: StaleCache) -> None:
    old, new = Gate(opened=True), Gate()
    assert cache.get("old", 1, old) == ({"n": 1}, False)
    old.release.clear()
    assert cache.get("old", 2, old) == ({"n": 1}, True)  # 옛 범위의 뒤 계산이 도는 중

    results: list[tuple[dict[str, str], bool]] = []
    thread = threading.Thread(
        target=lambda: results.append(cache.get("new", 2, lambda: new() and {"v": "new"})), daemon=True
    )
    thread.start()
    assert new.entered.acquire(timeout=WAIT)
    assert results == []  # 옛 값을 보이지 않고 기다린다
    new.release.set()
    thread.join(timeout=WAIT)
    assert results == [({"v": "new"}, False)]

    # 늦게 끝난 옛 범위의 계산은 새 범위의 값을 덮지 않는다.
    old.release.set()
    _until(lambda: not cache.refreshing)
    assert cache.get("new", 2, lambda: {"v": "다시 계산"}) == ({"v": "new"}, False)


def test_stale_cache_retries_after_failure(cache: StaleCache) -> None:
    def fail() -> dict[str, int]:
        raise ValueError("계산 실패")

    # 값이 없으면 기다리던 요청에 실패를 알리고, 다음 요청이 다시 계산한다.
    with pytest.raises(ValueError, match="계산 실패"):
        cache.get("s", 1, fail)
    assert cache.get("s", 1, lambda: {"n": 1}) == ({"n": 1}, False)

    # 뒤 계산이 실패하면 직전 값을 계속 보이고, 다음 요청이 다시 시작한다.
    assert cache.get("s", 2, fail) == ({"n": 1}, True)
    _until(lambda: not cache.refreshing)
    assert cache.get("s", 2, lambda: {"n": 2}) == ({"n": 1}, True)
    _until(lambda: cache.get("s", 2, fail) == ({"n": 2}, False))


def test_stale_cache_close_stops_running_computation_and_drops_its_result(cache: StaleCache) -> None:
    entered = threading.Event()
    finished = threading.Event()

    def compute() -> dict[str, int]:
        entered.set()
        assert cache.closing.wait(timeout=WAIT)  # 실제 계산은 이 신호를 보고 SQL을 멈춘다
        finished.set()
        return {"n": 1}

    cache.prepare("s", 1, compute)
    assert entered.wait(timeout=WAIT)
    cache.close()
    assert finished.is_set()  # close는 계산 스레드가 끝나기를 기다린다
    assert not cache.refreshing
    with pytest.raises(RuntimeError):
        cache.get("s", 1, lambda: {"n": 2})

    # 같은 앱을 다시 시작하면(시험·저장소 교체) 닫기 전 결과 없이 새로 센다.
    cache.open()
    assert cache.get("s", 1, lambda: {"n": 3}) == ({"n": 3}, False)


# ---------------------------------------------------------------- /api/sources


def _app(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake: Callable[..., dict[str, Any]], **kwargs: Any
) -> Any:
    monkeypatch.setattr(SearchRuntime, "start_warmup", lambda self: None)
    monkeypatch.setattr(BuildWorker, "start", lambda self: None)
    monkeypatch.setattr(build_api, "backlog", fake)
    settings = Settings(
        data_dir=tmp_path / "data", config_dir=tmp_path / "config", web_dist=tmp_path / "no-web"
    )
    return server.create_app(settings, **kwargs)


def _client(app: Any) -> TestClient:
    return TestClient(app, base_url="http://127.0.0.1:8765")


def _commit(data_dir: Path) -> None:
    with closing(open_store(data_dir)) as store, store.batch() as conn:
        conn.execute(
            "INSERT INTO mail(subject,received_at,created_at)"
            " VALUES ('시험','2026-11-09T09:00:00Z','2026-11-09T09:00:00Z')"
        )


class FakeBacklog:
    """DB의 메일 수를 대기 수로 돌려주는 가짜 계산. `gate`를 닫으면 열 때까지 끝나지 않는다."""

    def __init__(self) -> None:
        self.calls = 0
        self.gate = threading.Event()
        self.gate.set()
        self.error: Exception | None = None

    def __call__(self, conn: sqlite3.Connection, config: Any = None) -> dict[str, Any]:
        self.calls += 1
        assert self.gate.wait(timeout=WAIT)
        if self.error is not None:
            raise self.error
        count = int(conn.execute("SELECT COUNT(*) FROM mail").fetchone()[0])
        return {"remaining_mails": count, "seconds_per_mail": None, "estimated_days": None}


def _counts(client: TestClient) -> tuple[int, bool]:
    response = client.get("/api/sources")
    assert response.status_code == 200
    body = response.json()
    return body["interpretation"]["remaining_mails"], body["interpretation_stale"]


def test_sources_shows_previous_count_until_background_count_finishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeBacklog()
    with _client(_app(tmp_path, monkeypatch, fake)) as client:
        assert _counts(client) == (0, False)
        assert fake.calls == 1

        fake.gate.clear()
        _commit(tmp_path / "data")
        assert _counts(client) == (0, True)
        _commit(tmp_path / "data")
        assert _counts(client) == (0, True)
        _until(lambda: fake.calls == 2)
        fake.gate.set()
        _until(lambda: _counts(client) == (2, False))


def test_sources_waits_for_new_count_after_setting_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """시작일이 바뀌면 옛 값은 다른 뜻이므로 보이지 않고 새 계산을 기다린다."""
    fake = FakeBacklog()
    app = _app(tmp_path, monkeypatch, fake)
    with _client(app) as client:
        assert _counts(client) == (0, False)
        _commit(tmp_path / "data")
        fake.gate.clear()
        save_start_date(app.state.store.config, date(2026, 12, 1))

        got: list[tuple[int, bool]] = []
        thread = threading.Thread(target=lambda: got.append(_counts(client)), daemon=True)
        thread.start()
        _until(lambda: fake.calls == 2)
        time.sleep(0.1)
        assert got == []
        fake.gate.set()
        thread.join(timeout=WAIT)
        assert got == [(1, False)]


def test_sources_keeps_previous_count_and_retries_when_background_count_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeBacklog()
    with _client(_app(tmp_path, monkeypatch, fake)) as client:
        assert _counts(client) == (0, False)
        fake.error = sqlite3.OperationalError("시험 실패")
        _commit(tmp_path / "data")
        assert _counts(client) == (0, True)
        _until(lambda: fake.calls == 2)
        # 실패한 계산이 정리된 뒤의 요청이 다시 시작하고, 그때까지 직전 값을 보인다.
        fake.error = None
        _until(lambda: _counts(client) == (1, False))


def test_server_start_counts_in_background_without_delaying_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """요청이 없어도 서버가 켜지면 한 번 세어 두고, 그사이 온 요청은 같은 계산을 함께 기다린다."""
    fake = FakeBacklog()
    fake.gate.clear()
    with _client(_app(tmp_path, monkeypatch, fake)) as client:  # 계산이 끝나지 않아도 시작은 끝난다
        _until(lambda: fake.calls == 1)
        assert client.get("/api/health").status_code == 200
        got: list[tuple[int, bool]] = []
        thread = threading.Thread(target=lambda: got.append(_counts(client)), daemon=True)
        thread.start()
        time.sleep(0.1)
        assert got == []
        fake.gate.set()
        thread.join(timeout=WAIT)
        assert got == [(0, False)]
        assert fake.calls == 1


def test_count_is_not_prepared_when_cache_is_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeBacklog()
    with _client(_app(tmp_path, monkeypatch, fake, build_cache_ttl=0.0)) as client:
        assert fake.calls == 0
        assert _counts(client) == (0, False)
        _commit(tmp_path / "data")
        assert _counts(client) == (1, False)


def test_restarted_app_does_not_show_count_of_previous_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """저장소가 바뀌면(초기화로 폴더를 바꾼 뒤 다시 열기) 옛 저장소의 값을 쓰지 않는다."""
    fake = FakeBacklog()
    data = tmp_path / "data"
    app = _app(tmp_path, monkeypatch, fake)
    _commit(data)
    with _client(app) as client:
        assert _counts(client) == (1, False)
    # 닫은 뒤 남은 연결이 없어야 Windows에서 폴더 이름을 바꿀 수 있다.
    data.rename(tmp_path / "data.before-reset")
    with _client(app) as client:
        assert _counts(client) == (0, False)


def test_store_swap_ignores_count_still_running_on_previous_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """옛 저장소를 세는 중에 저장소가 바뀌면 그 결과를 새 저장소의 값으로 쓰지 않는다."""
    data = tmp_path / "data"
    started, release = threading.Event(), threading.Event()

    def fake(conn: sqlite3.Connection, config: Any = None) -> dict[str, Any]:
        count = int(conn.execute("SELECT COUNT(*) FROM mail").fetchone()[0])
        if count:
            started.set()
            assert release.wait(timeout=WAIT)
        return {"remaining_mails": count, "seconds_per_mail": None, "estimated_days": None}

    _commit(data)
    other = open_store(tmp_path / "other", tmp_path / "config")
    stores: list[Any] = []
    real_router = server.build_router

    def router(get_store: Callable[[], Any], *args: Any, **kwargs: Any) -> Any:
        return real_router(lambda: stores[0] if stores else get_store(), *args, **kwargs)

    monkeypatch.setattr(server, "build_router", router)
    try:
        with _client(_app(tmp_path, monkeypatch, fake)) as client:
            assert started.wait(timeout=WAIT)
            stores.append(other)
            assert _counts(client) == (0, False)
            release.set()
            time.sleep(0.1)
            assert _counts(client) == (0, False)
    finally:
        release.set()
        other.close()


def test_shutdown_interrupts_running_count(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """서버를 끄면 세던 SQL을 멈추고 연결을 닫는다. 끝까지 기다리거나 남겨 두지 않는다."""
    started = threading.Event()
    outcome: list[str] = []

    def endless(conn: sqlite3.Connection, config: Any = None) -> dict[str, Any]:
        started.set()
        try:
            conn.execute(
                "WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM n) SELECT COUNT(*) FROM n"
            ).fetchone()
        except sqlite3.OperationalError as exc:
            outcome.append(str(exc))
            raise
        return {}

    with _client(_app(tmp_path, monkeypatch, endless)):
        assert started.wait(timeout=WAIT)
        stopped = time.perf_counter()
    assert outcome == ["interrupted"]
    assert time.perf_counter() - stopped < WAIT
    (tmp_path / "data").rename(tmp_path / "moved")


@pytest.mark.timing
def test_sources_answers_quickly_while_count_is_slow(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """세는 데 1초 걸려도 커밋이 이어지는 동안의 `/sources`는 0.3초 안에 답한다."""
    fake = FakeBacklog()

    def slow(conn: sqlite3.Connection, config: Any = None) -> dict[str, Any]:
        time.sleep(1.0)
        return fake(conn, config)

    with _client(_app(tmp_path, monkeypatch, slow)) as client:
        assert _counts(client) == (0, False)
        for _ in range(5):
            _commit(tmp_path / "data")
            started = time.perf_counter()
            _, stale = _counts(client)
            elapsed = time.perf_counter() - started
            assert stale
            assert elapsed < 0.3, f"직전 값을 {elapsed:.3f}초 기다렸습니다"
        _until(lambda: _counts(client) == (5, False))
