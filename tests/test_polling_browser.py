"""되풀이해 읽는 화면이 서버에 요청을 쌓지 않는지 실제 브라우저로 본다(응답성 지침)."""

from __future__ import annotations

import importlib.util
import os
import socket
import sys
import threading
import time
from collections import Counter
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
import uvicorn

from mailmgr.app.config import Settings
from mailmgr.app.server import create_app

pytestmark = pytest.mark.skipif(os.environ.get("MAILMGR_TEST_BROWSER") != "1", reason="브라우저 옵트인")

HEALTH = "/api/health"
BUILDS = "/api/builds/current"
SOURCES = "/api/sources"
DOWNLOAD = "/api/embedding/download"


class Api:
    """정한 경로의 응답을 시험이 쥔다. `hold`에 넣은 경로는 `release`할 때까지 답하지 않는다."""

    def __init__(self, page: Any, answers: dict[str, Any]) -> None:
        self.answers = answers
        self.hold: set[str] = set()
        self.seen: Counter[str] = Counter()
        self.waiting: dict[str, list[Any]] = {}
        for path in answers:
            page.route(f"**{path}", self._handle)

    def _handle(self, route: Any) -> None:
        path = urlsplit(route.request.url).path
        self.seen[path] += 1
        if path in self.hold:
            self.waiting.setdefault(path, []).append(route)
        else:
            route.fulfill(json=self.answers[path])

    def release(self, path: str) -> None:
        self.hold.discard(path)
        for route in self.waiting.pop(path, []):
            route.fulfill(json=self.answers[path])


def build(state: str) -> dict[str, Any]:
    return {"items": [{"id": 1, "kind": "sync", "state": state, "error": None, "steps": []}], "stages": []}


def sources(remaining: int, stale: bool) -> dict[str, Any]:
    return {
        "items": [],
        "office_pending": 0,
        "interpretation": {"remaining_mails": remaining, "estimated_days": None},
        "interpretation_stale": stale,
    }


@pytest.fixture
def screen(tmp_path: Path) -> Iterator[tuple[Any, str]]:
    from playwright.sync_api import sync_playwright

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    app = create_app(Settings(data_dir=tmp_path / "data", port=port))
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host="127.0.0.1",
            port=port,
            access_log=False,
            log_level="critical",
            timeout_graceful_shutdown=5,
        )
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    until = time.monotonic() + 15
    while not server.started and time.monotonic() < until:
        time.sleep(0.01)
    assert server.started
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page(viewport={"width": 1440, "height": 1000})
            page.set_default_timeout(5000)
            page.route("**/api/setup", lambda route: route.fulfill(json=SETUP))
            yield page, f"http://127.0.0.1:{port}"
            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=15)


SETUP = {
    "completed": True,
    "current_step": 5,
    "embedding_model": None,
    "model_locked": False,
    "data_dir": "synthetic",
    "ollama_tested": True,
}


def opened(page: Any, url: str, answers: dict[str, Any], hold: tuple[str, ...] = ()) -> Api:
    """가짜 시계를 단 화면을 연다. 시간은 시험이 `later`로만 흘린다."""
    api = Api(page, {HEALTH: {"status": "ok", "build": None}, **answers})
    api.hold.update(hold)
    page.clock.install()
    page.goto(url)
    return api


def later(page: Any, seconds: int) -> None:
    """가짜 시계를 1초씩 흘리며 그 사이 온 요청을 처리한다."""
    for _ in range(seconds):
        page.clock.run_for(1000)
        page.wait_for_timeout(20)


def set_hidden(page: Any, hidden: bool) -> None:
    page.evaluate(
        """hidden => {
          Object.defineProperty(document, 'hidden', { configurable: true, get: () => hidden })
          document.dispatchEvent(new Event('visibilitychange'))
        }""",
        hidden,
    )
    page.wait_for_timeout(50)


def wait_seen(page: Any, api: Api, path: str, count: int) -> None:
    until = time.monotonic() + 5
    while api.seen[path] < count and time.monotonic() < until:
        page.wait_for_timeout(20)
    assert api.seen[path] >= count


def test_build_poll_waits_for_the_previous_answer(screen: tuple[Any, str]) -> None:
    page, origin = screen
    api = opened(
        page, origin + "/#sources", {BUILDS: build("running"), SOURCES: sources(0, False)}, (BUILDS,)
    )
    wait_seen(page, api, BUILDS, 1)
    first = api.seen[BUILDS]  # 열자마자 보낸 것
    later(page, 20)
    assert api.seen[BUILDS] == first  # 서버가 20초 답하지 않아도 더 보내지 않는다
    api.release(BUILDS)
    page.get_by_text("지금 동기화 · 진행 중", exact=False).wait_for()
    later(page, 3)
    assert first + 2 <= api.seen[BUILDS] <= first + 4  # 실행 중에는 1초마다


@pytest.mark.parametrize("path", [BUILDS, HEALTH])
def test_hidden_tab_stops_polling_and_reads_once_on_return(screen: tuple[Any, str], path: str) -> None:
    page, origin = screen
    api = opened(page, origin + "/#sources", {BUILDS: build("running"), SOURCES: sources(0, False)})
    page.get_by_text("지금 동기화 · 진행 중", exact=False).wait_for()
    later(page, 6)
    set_hidden(page, True)
    before = api.seen[path]
    later(page, 30)
    assert api.seen[path] == before
    set_hidden(page, False)
    wait_seen(page, api, path, before + 1)  # 시계를 흘리지 않아도 바로 읽는다
    assert api.seen[path] == before + 1


def test_recounted_backlog_replaces_the_stale_number(screen: tuple[Any, str]) -> None:
    from playwright.sync_api import expect

    page, origin = screen
    api = opened(page, origin + "/#sources", {BUILDS: build("done"), SOURCES: sources(120, True)})
    waiting = page.get_by_role("status").filter(has_text="AI 정리 대기")
    expect(waiting).to_contain_text("AI 정리 대기 120통 (다시 세는 중)")
    api.answers[SOURCES] = sources(37, False)
    later(page, 11)
    expect(waiting).to_contain_text("AI 정리 대기 37통")
    expect(waiting).not_to_contain_text("다시 세는 중")
    # 다 센 뒤에는 30초 안에 다시 읽지 않는다.
    counted = api.seen[SOURCES]
    later(page, 15)
    assert api.seen[SOURCES] == counted


def test_sources_are_read_again_when_a_build_ends(screen: tuple[Any, str]) -> None:
    page, origin = screen
    api = opened(page, origin + "/#sources", {BUILDS: build("running"), SOURCES: sources(5, True)})
    page.get_by_text("지금 동기화 · 진행 중", exact=False).wait_for()
    opening = api.seen[SOURCES]
    later(page, 20)
    assert api.seen[SOURCES] == opening  # 실행 중에는 응답마다 다시 세게 하지 않는다
    api.answers[BUILDS] = build("done")
    later(page, 2)
    assert api.seen[SOURCES] == opening + 1


def test_model_download_poll_waits_for_the_previous_answer(screen: tuple[Any, str]) -> None:
    from playwright.sync_api import expect

    page, origin = screen
    progress = {"state": "downloading", "model": "synthetic/model", "received_bytes": 1, "total_bytes": 10}
    api = opened(page, origin + "/#settings", {DOWNLOAD: progress})
    page.get_by_role("tab", name="데이터 관리", exact=True).click()
    expect(page.get_by_text("synthetic/model · 내려받는 중")).to_be_visible()
    api.hold.add(DOWNLOAD)
    before = api.seen[DOWNLOAD]
    later(page, 20)
    assert api.seen[DOWNLOAD] == before + 1
    api.answers[DOWNLOAD] = {**progress, "state": "ready"}
    api.release(DOWNLOAD)
    expect(page.get_by_text("synthetic/model · 준비됨")).to_be_visible()
    done = api.seen[DOWNLOAD]
    later(page, 5)
    assert api.seen[DOWNLOAD] == done


def test_diag_scenario_opens_settings_like_the_screen(screen: tuple[Any, str]) -> None:
    """회사 PC에서 재는 흉내(scripts/diag_web_hang.py)가 설정 화면이 실제로 보내는 읽기와 같다."""
    script = Path(__file__).resolve().parents[1] / "scripts" / "diag_web_hang.py"
    spec = importlib.util.spec_from_file_location("diag_web_hang", script)
    assert spec and spec.loader
    diag = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = diag
    spec.loader.exec_module(diag)

    page, origin = screen
    sent: set[str] = set()
    page.on("request", lambda r: sent.add(urlsplit(r.url).path) if "/api/" in r.url else None)
    page.goto(origin + "/#settings")
    page.get_by_role("tab", name="일반", exact=True).wait_for()
    for name in diag.SETTINGS_TABS:
        page.get_by_role("tab", name=name, exact=True).click()
        page.wait_for_load_state("networkidle")
        page.wait_for_timeout(300)
    always = {HEALTH, "/api/setup"}  # 상단 표시와 앱 시작이 보내는 것
    assert sent - always == {path for paths in diag.SETTINGS_TABS.values() for path in paths}
