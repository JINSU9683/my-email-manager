"""초기 구축 탭을 나갔다 돌아와도 서버의 현재 단계로 마법사를 다시 연다."""

from __future__ import annotations

import os
import re
import socket
import threading
import time
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest
import uvicorn

from features.ingestion.test_capture_start_date import INBOX, FakeMailbox
from mailmgr.app.assembly import open_store
from mailmgr.app.build import api as build_api
from mailmgr.app.build import worker
from mailmgr.app.build.api import set_setting
from mailmgr.app.config import Settings
from mailmgr.app.search_runtime import SearchRuntime
from mailmgr.app.server import create_app
from mailmgr.core.jobs import BatchContext, BatchResult
from mailmgr.core.store import Store
from mailmgr.features.ingestion.com_job import register_outlook

pytestmark = pytest.mark.skipif(os.environ.get("MAILMGR_TEST_BROWSER") != "1", reason="브라우저 옵트인")


def test_wizard_reloads_step_when_returning_to_tab(tmp_path: Path) -> None:
    sync_api = pytest.importorskip("playwright.sync_api")
    data = tmp_path / "data"
    Store(data).close()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(
            create_app(Settings(port=port, data_dir=data)),
            host="127.0.0.1",
            port=port,
            log_level="critical",
            timeout_graceful_shutdown=5,
            access_log=False,
        )
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    until = time.monotonic() + 15
    while not server.started and thread.is_alive() and time.monotonic() < until:
        time.sleep(0.01)
    assert server.started
    try:
        with sync_api.sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page()
            page.goto(f"http://127.0.0.1:{port}/#sources")
            page.get_by_role("heading", name="1. 환경 점검", exact=True).wait_for()

            # 페이지를 연 뒤 서버 쪽 진행이 바뀐다(LLM 연결 시험 통과 → 4단계).
            store = Store(data)
            try:
                set_setting(store, "setup.ollama_tested", True)
            finally:
                store.close()

            page.get_by_role("button", name="설정", exact=True).click()
            page.get_by_role("button", name="초기 구축", exact=True).click()
            page.get_by_role("heading", name="4. 가져올 곳", exact=True).wait_for(timeout=5000)
            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=15)


def _serve(data: Path) -> tuple[uvicorn.Server, threading.Thread, int]:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(
            create_app(Settings(port=port, data_dir=data)),
            host="127.0.0.1",
            port=port,
            log_level="critical",
            timeout_graceful_shutdown=5,
            access_log=False,
        )
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    until = time.monotonic() + 15
    while not server.started and thread.is_alive() and time.monotonic() < until:
        time.sleep(0.01)
    assert server.started
    return server, thread, port


def test_initial_import_waits_for_start_date_save(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sync_api = pytest.importorskip("playwright.sync_api")
    data = tmp_path / "data"
    box = FakeMailbox({"old": 1, "new": 20})
    with closing(open_store(data)) as store:
        with store.batch() as conn:
            register_outlook(conn, box, [INBOX])
        set_setting(store, "setup.ollama_tested", True)
        set_setting(store, "embedding.model", "test-model")
    monkeypatch.setattr(build_api, "cached_model", lambda _: True)
    monkeypatch.setattr(SearchRuntime, "start_warmup", lambda _: None)
    monkeypatch.setattr(
        worker, "connect_outlook", lambda _: SimpleNamespace(mailbox=lambda: box, close=lambda: None)
    )

    class NoopStage:
        def __init__(self, kind: str) -> None:
            self.kind = kind

        def run_batch(self, ctx: BatchContext, cursor: object) -> BatchResult:
            return BatchResult(None, 0, True)

    # 수집 경로는 실제로 돌리고, 후속 정규화·색인은 이 시험에서 격리한다.
    monkeypatch.setattr(
        worker, "handlers", lambda *_: {kind: NoopStage(kind) for kind in worker.WAVE_PIPELINE}
    )
    monkeypatch.setattr(worker, "gateway", lambda *_: None)
    monkeypatch.setattr(worker, "pending_pipeline", lambda *_, **__: [])
    server, thread, port = _serve(data)
    held: list[sync_api.Route] = []

    def hold_save(route: sync_api.Route) -> None:
        if route.request.method == "POST":
            held.append(route)
        else:
            route.continue_()

    try:
        with sync_api.sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page()
            page.route("**/api/settings/start-date", hold_save)
            url = f"http://127.0.0.1:{port}"
            page.goto(url + "/#sources")
            page.get_by_role("heading", name="4. 가져올 곳", exact=True).wait_for()
            next_button = page.get_by_role("button", name="다음", exact=True)
            date_input = page.get_by_label("시작일", exact=True)
            sync_api.expect(next_button).to_be_enabled()
            with page.expect_request(
                lambda req: req.url.endswith("/api/settings/start-date") and req.method == "POST"
            ):
                date_input.fill("2026-03-12")
            sync_api.expect(next_button).to_be_disabled(timeout=1000)
            held.pop().fulfill(status=409, json={"detail": "시험용 저장 실패"})
            sync_api.expect(page.get_by_text("시험용 저장 실패", exact=False)).to_be_visible()
            sync_api.expect(next_button).to_be_disabled()

            with page.expect_request(
                lambda req: req.url.endswith("/api/settings/start-date") and req.method == "POST"
            ):
                date_input.fill("2026-03-12")
            with page.expect_response(
                lambda res: res.url.endswith("/api/settings/start-date") and res.request.method == "POST"
            ) as saved:
                held.pop().continue_()
            assert saved.value.ok
            sync_api.expect(next_button).to_be_enabled()
            next_button.click()
            with page.expect_response(
                lambda res: res.url.endswith("/api/builds") and res.request.method == "POST"
            ) as build:
                page.locator("#build-progress").get_by_role(
                    "button", name="처음 가져오기 시작", exact=True
                ).click()
            assert build.value.ok
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                current = page.request.get(url + "/api/builds/current").json()["current"]
                if current["state"] in {"done", "failed"}:
                    break
                time.sleep(0.05)
            assert current["state"] == "done"
            assert box.fetched == ["EID-new"]
            stored = page.request.get(url + "/api/settings/start-date").json()
            assert stored["date"] == "2026-03-12"
            assert sum(stored["stored"]["days"].values()) == 1
            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=15)


def test_wizard_layout_puts_required_action_first(tmp_path: Path) -> None:
    """실사용 점검(가져오기 초기화 설계 3절 "실사용 점검 뒤 고침")에서 헷갈렸던 배치."""
    sync_api = pytest.importorskip("playwright.sync_api")
    data = tmp_path / "data"
    store = open_store(data)
    try:
        set_setting(store, "setup.ollama_tested", True)
    finally:
        store.close()
    server, thread, port = _serve(data)
    try:
        with sync_api.sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page(viewport={"width": 1280, "height": 800})
            page.goto(f"http://127.0.0.1:{port}/#sources")
            page.get_by_role("heading", name="4. 가져올 곳", exact=True).wait_for()
            footer = page.locator(".wizard-footer")
            assert footer.evaluate("e => getComputedStyle(e).position") == "sticky"

            # 3단계: 필수 Ollama가 맨 위, 다른 연결과 추가 양식은 접힌 선택 칸.
            page.get_by_role("button", name="이전", exact=True).click()
            page.get_by_role("heading", name="3. LLM 연결", exact=True).wait_for()
            connections = page.get_by_role("region", name="LLM 연결")
            sync_api.expect(connections.locator(".endpoint").first).to_contain_text("ollama")
            sync_api.expect(connections.locator(".endpoint").first).to_contain_text("필수")
            optional = connections.locator("details", has_text="사내·외부 연결 추가(선택)")
            sync_api.expect(optional).to_have_count(1)
            assert optional.evaluate("e => e.open") is False

            # 2단계: 권장 모델과 열의 뜻.
            page.get_by_role("button", name="이전", exact=True).click()
            page.get_by_role("heading", name="2. 임베딩 모델", exact=True).wait_for()
            sync_api.expect(page.get_by_text("(권장)")).to_have_count(1)
            sync_api.expect(page.get_by_text("잘 모르겠으면", exact=False)).to_be_visible()

            # 5단계: 시작 전에는 시작 버튼만, 빈 진행 표는 없다.
            store = open_store(data)
            try:
                with store.batch() as conn:
                    conn.execute(
                        "INSERT INTO source(kind,path,store_record_key,status)"
                        " VALUES ('pst','x.pst','k','active')"
                    )
            finally:
                store.close()
            page.reload()
            page.get_by_role("heading", name="4. 가져올 곳", exact=True).wait_for()
            page.get_by_role("button", name="다음", exact=True).click()
            page.get_by_role("heading", name="5. 처음 가져오기", exact=True).wait_for()
            progress = page.locator("#build-progress")
            start = progress.get_by_role("button", name="처음 가져오기 시작", exact=True)
            sync_api.expect(start).to_be_visible()
            sync_api.expect(page.get_by_role("table", name="가져오기 단계 진행")).to_have_count(0)
            page.screenshot(path=".pytest_cache/wizard-step5.png")

            # 6단계: 마치는 버튼 이름과 결과 안내.
            store = open_store(data)
            try:
                with store.batch() as conn:
                    conn.execute(
                        "INSERT INTO build(kind,state,params,created_at,finished_at)"
                        " VALUES ('initial','done','{}','2026-11-30','2026-11-30')"
                    )
            finally:
                store.close()
            page.reload()
            page.get_by_role("heading", name="6. 일정 등록", exact=True).wait_for()
            sync_api.expect(page.get_by_role("button", name="일정 없이 마치기", exact=True)).to_be_visible()
            sync_api.expect(page.get_by_text("마치면 메일함으로 이동합니다", exact=False)).to_be_visible()
            page.screenshot(path=".pytest_cache/wizard-step6.png", full_page=True)
            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=15)


def test_tab_before_setup_offers_wizard_and_render_error_is_recoverable(tmp_path: Path) -> None:
    """재점검 새 01: 구축 전 탭은 마법사로 가는 버튼을, 그리다 난 오류는 빈 화면 대신 복구 안내를 보인다."""
    sync_api = pytest.importorskip("playwright.sync_api")
    data = tmp_path / "data"
    open_store(data).close()
    server, thread, port = _serve(data)
    try:
        with sync_api.sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page()
            page.goto(f"http://127.0.0.1:{port}/#mail")
            page.get_by_role("button", name="초기 구축으로 가기", exact=True).click()
            page.get_by_role("heading", name="1. 환경 점검", exact=True).wait_for(timeout=5000)

            store = open_store(data)
            try:
                set_setting(store, "setup.completed_at", "2026-11-30T00:00:00+00:00")
            finally:
                store.close()
            # 메일함 응답이 깨져 화면이 그리다 오류를 낸다.
            broken = re.compile(r".*/api/mailbox\?.*")
            page.route(
                broken, lambda route: route.fulfill(json={"items": [None], "next_cursor": None, "total": 1})
            )
            page.goto(f"http://127.0.0.1:{port}/#mail")
            page.reload()  # 주소의 #만 바뀌면 다시 읽지 않는다.
            sync_api.expect(page.get_by_text("화면을 그리지 못했습니다", exact=False)).to_be_visible(
                timeout=5000
            )
            sync_api.expect(page.get_by_role("button", name="다시 읽기", exact=True)).to_be_visible()
            page.unroute(broken)
            page.get_by_role("button", name="처음 화면으로", exact=True).click()
            sync_api.expect(page.get_by_text("화면을 그리지 못했습니다", exact=False)).to_have_count(0)
            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=15)
