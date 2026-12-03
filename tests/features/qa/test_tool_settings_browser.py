"""설정 → 도구 탭(2026-12-03, 에이전트 도구·스킬 설정 설계). 화면 빌드 뒤 직렬로 돈다."""

import os
import socket
import threading
import time
from pathlib import Path

import pytest
import uvicorn

from mailmgr.app.config import Settings
from mailmgr.app.server import create_app

pytestmark = pytest.mark.skipif(os.environ.get("MAILMGR_TEST_BROWSER") != "1", reason="브라우저 옵트인")


@pytest.fixture
def screen(tmp_path: Path):
    from playwright.sync_api import sync_playwright

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    settings = Settings(data_dir=tmp_path / "data", config_dir=tmp_path / "config", port=port)
    server = uvicorn.Server(
        uvicorn.Config(
            create_app(settings), host="127.0.0.1", port=port, access_log=False, log_level="critical"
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
            page.goto(f"http://127.0.0.1:{port}/#settings")
            yield page, f"http://127.0.0.1:{port}"
            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=15)


def open_tools(page):
    page.get_by_role("tab", name="도구", exact=True).click()
    page.get_by_role("switch", name="list_mails 켜기").wait_for()


def main_tool(base, page, name):
    agents = page.request.get(base + "/api/qa/tools").json()["agents"]
    return next(t for t in agents[0]["tools"] if t["name"] == name)


def test_tools_tab_toggle_persists_and_locks_required(screen):
    page, base = screen
    open_tools(page)
    picker = page.get_by_role("tablist", name="에이전트 고르기")
    assert picker.get_by_role("tab").all_inner_texts() == ["메인 에이전트", "읽기·탐색", "근거 찾기"]
    group = page.get_by_role("checkbox", name="기본 도구 모두 켜기")
    assert group.get_attribute("aria-checked") == "true"
    page.get_by_role("switch", name="list_unreplied 켜기").click()
    until = time.monotonic() + 5
    while main_tool(base, page, "list_unreplied")["enabled"] and time.monotonic() < until:
        time.sleep(0.05)
    assert main_tool(base, page, "list_unreplied")["enabled"] is False
    assert group.get_attribute("aria-checked") == "mixed"
    page.get_by_text("모델이 부르려다 거절될 수 있습니다").wait_for()
    assert page.get_by_role("switch", name="submit_answer 켜기").is_disabled()
    page.reload()
    open_tools(page)
    assert page.get_by_role("switch", name="list_unreplied 켜기").get_attribute("aria-checked") == "false"


def test_tool_popup_search_and_fixed_agent(screen):
    page, _ = screen
    open_tools(page)
    page.get_by_role("button", name="list_mails", exact=True).click()
    dialog = page.get_by_role("dialog")
    dialog.get_by_role("cell", name="period", exact=True).wait_for()
    assert "자" in dialog.inner_text()  # 글자 수
    page.keyboard.press("Escape")
    dialog.wait_for(state="hidden")
    page.get_by_label("도구 찾기").fill("unreplied")
    builtin = page.get_by_role("list", name="기본 도구")
    assert builtin.get_by_role("listitem").count() == 1
    page.get_by_role("tab", name="근거 찾기", exact=True).click()
    page.get_by_text("도구 없이 정해진 순서로 동작합니다").wait_for()
