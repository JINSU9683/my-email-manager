"""설정 → 도구 탭(2026-12-03, 에이전트 도구·스킬 설정 설계). 화면 빌드 뒤 직렬로 돈다."""

import os
import socket
import threading
import time
from pathlib import Path

import pytest
import uvicorn
from playwright.sync_api import expect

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
            create_app(settings),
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
            context = browser.new_context(viewport={"width": 1440, "height": 1000})
            context.set_default_timeout(5000)
            page = context.new_page()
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


def test_tool_tab_shows_slash_and_invocation(screen):
    page, _ = screen
    open_tools(page)
    skills = page.get_by_role("list", name="스킬")
    for name, invocation in (("reply", "직접 호출"), ("period_digest", "자동")):
        row = skills.get_by_role("listitem").filter(
            has=page.get_by_role("button", name=f"/{name}", exact=True)
        )
        expect(row).to_contain_text(invocation)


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


def test_pending_tool_save_survives_settings_tab_round_trip(screen):
    page, base = screen
    open_tools(page)
    toggle = page.get_by_role("switch", name="list_unreplied 켜기")
    routes = []
    page.route("**/api/qa/tools/qa_main", lambda route: routes.append(route))
    with page.expect_request(lambda request: request.method == "PUT" and "/qa/tools/" in request.url):
        toggle.click()
    page.get_by_role("tab", name="일반", exact=True).click()
    page.get_by_role("tab", name="도구", exact=True).click()
    status = page.get_by_role("region", name="도구와 스킬").get_by_role("status")
    expect(toggle.or_(status.filter(has_text="저장 중…"))).to_be_visible()
    with page.expect_response(
        lambda response: response.request.method == "PUT" and "/qa/tools/" in response.url
    ):
        routes[0].continue_()
    expect(toggle).to_have_attribute("aria-checked", "false")
    assert main_tool(base, page, "list_unreplied")["enabled"] is False


def test_tool_changes_in_two_browser_tabs_are_merged(screen):
    page, base = screen
    another = page.context.new_page()
    another.goto(f"{base}/#settings")
    open_tools(page)
    open_tools(another)
    for tab, name in [(page, "list_unreplied"), (another, "list_mails")]:
        toggle = tab.get_by_role("switch", name=f"{name} 켜기")
        toggle.click()
        expect(toggle).to_have_attribute("aria-checked", "false")
    expect(another.get_by_role("switch", name="list_unreplied 켜기")).to_have_attribute(
        "aria-checked", "false"
    )
    assert main_tool(base, page, "list_unreplied")["enabled"] is False


def test_tool_popup_closes_when_backdrop_is_clicked(screen):
    page, _ = screen
    open_tools(page)
    trigger = page.get_by_role("button", name="plan", exact=True)
    trigger.click()
    dialog = page.get_by_role("dialog")
    dialog.get_by_role("heading", name="plan").click()
    expect(dialog).to_be_visible()
    page.mouse.click(10, 10)
    expect(dialog).to_be_hidden()
    expect(trigger).to_be_focused()


@pytest.mark.parametrize("name", ["설정 하위 탭", "에이전트 고르기"])
def test_tool_settings_tabs_show_selection(screen, name):
    page, _ = screen
    open_tools(page)
    page.mouse.move(0, 0)
    tabs = page.get_by_role("tablist", name=name)
    current = tabs.get_by_role("tab", selected=True)
    other = tabs.get_by_role("tab", selected=False).first
    assert current.evaluate("el => getComputedStyle(el).fontWeight") != other.evaluate(
        "el => getComputedStyle(el).fontWeight"
    )


def test_agent_picker_tabs_use_arrow_keys(screen):
    page, _ = screen
    open_tools(page)
    tabs = page.get_by_role("tablist", name="에이전트 고르기")
    main = tabs.get_by_role("tab", name="메인 에이전트")
    explore = tabs.get_by_role("tab", name="읽기·탐색")
    main.press("ArrowRight")
    expect(explore).to_be_focused()
    expect(explore).to_have_attribute("aria-selected", "true")
    explore.press("ArrowLeft")
    expect(main).to_have_attribute("aria-selected", "true")


def test_tool_rows_keep_descriptions_visible_on_narrow_screens(screen):
    page, _ = screen
    page.set_viewport_size({"width": 480, "height": 900})
    open_tools(page)
    for name in ("recall", "read_skill"):
        row = page.get_by_role("listitem").filter(has=page.get_by_role("button", name=name, exact=True))
        desc = row.locator(".tool-desc")
        tags = row.locator(".tool-tags")
        assert desc.evaluate("el => el.clientWidth") > 0
        assert tags.evaluate("el => el.offsetTop") > desc.evaluate("el => el.offsetTop")
    assert page.evaluate("document.documentElement.scrollWidth") == 480


def test_locked_tool_switches_expose_their_reasons(screen):
    page, _ = screen
    open_tools(page)
    expect(page.get_by_role("switch", name="submit_answer 켜기")).to_have_accessible_description(
        "답을 내는 데 필요한 필수 도구입니다"
    )
    expect(page.get_by_role("switch", name="read_skill 켜기")).to_have_accessible_description(
        "켜진 스킬이 있으면 자동으로 들어갑니다"
    )


def test_tool_save_shows_status_above_list_and_can_retry_after_connection_failure(screen):
    page, _ = screen
    open_tools(page)
    toggle = page.get_by_role("switch", name="list_unreplied 켜기")
    status = page.get_by_role("region", name="도구와 스킬").get_by_role("status")
    routes = []
    page.route("**/api/qa/tools/qa_main", lambda route: routes.append(route), times=1)
    with page.expect_request(lambda request: request.method == "PUT" and "/qa/tools/" in request.url):
        toggle.click()
    expect(status).to_have_text("저장 중…")
    assert status.bounding_box()["y"] < page.get_by_role("list", name="기본 도구").bounding_box()["y"]
    routes[0].abort("connectionrefused")
    expect(status).to_have_text("저장하지 못했습니다. 다시 시도하세요: 서버에 연결할 수 없습니다.")
    expect(toggle).to_have_attribute("aria-checked", "true")
    toggle.click()
    expect(status).to_have_text("저장했습니다")
    expect(toggle).to_have_attribute("aria-checked", "false")


def test_bad_tool_settings_file_save_explains_how_to_recover(screen, tmp_path):
    page, _ = screen
    open_tools(page)
    path = tmp_path / "config" / "settings.yaml"
    path.parent.mkdir(exist_ok=True)
    invalid = "version: 1\nqa:\n  agents:\n    qa_main:\n      disabled_tools: list_mails\n"
    path.write_text(invalid, encoding="utf-8")
    toggle = page.get_by_role("switch", name="list_mails 켜기")
    with page.expect_response(lambda response: response.request.method == "PUT") as saved:
        toggle.click()
    assert saved.value.status == 422
    message = page.get_by_role("region", name="도구와 스킬").get_by_role("status")
    expect(message).to_contain_text("목록을 입력하세요")
    expect(message).to_contain_text("설정 파일을 고친 뒤 다시 시도하세요")
    assert path.read_text(encoding="utf-8") == invalid


def test_group_toggle_describes_filtered_scope(screen):
    page, _ = screen
    open_tools(page)
    page.get_by_label("도구 찾기").fill("list_mails")
    group = page.get_by_role("checkbox", name="기본 도구 모두 켜기")
    expect(group).to_have_accessible_description(
        "필수·자동 도구를 뺀 12개를 모두 끄기(찾기로 숨긴 도구 포함)"
    )
    group.click()
    expect(group).to_have_accessible_description(
        "필수·자동 도구를 뺀 12개를 모두 켜기(찾기로 숨긴 도구 포함)"
    )
