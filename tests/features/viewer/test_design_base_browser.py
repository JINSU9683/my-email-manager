"""U4: 같은 합성 데이터로 기존 화면 픽셀과 질문 테마의 경계를 검증한다."""

from __future__ import annotations

import json
import os
import socket
import threading
import time
from pathlib import Path

import pytest
import uvicorn

from mailmgr.app.config import Settings
from mailmgr.app.server import create_app
from mailmgr.features.ingestion.normalize import Normalizer

from ..ingestion.synth import put
from .test_viewer import env as env
from .test_viewer import synthetic

pytestmark = pytest.mark.skipif(os.environ.get("MAILMGR_TEST_BROWSER") != "1", reason="브라우저 옵트인")
ARTIFACTS = Path(__file__).resolve().parents[3] / ".pytest_cache/u4"


@pytest.fixture
def design_screen(env):
    from playwright.sync_api import sync_playwright

    store, cap, scan, folder = env
    mid = put(cap, scan, folder, synthetic("<p>디자인 기반 합성 메일 본문입니다.</p>"))
    Normalizer(store.writer, store.blobs).normalize(mid)
    store.writer.execute("INSERT INTO triage_override VALUES (?,'indexed','now')", (mid,))
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    settings = Settings(data_dir=store.data_dir, config_dir=store.config.config_dir, port=port)
    if baseline := os.environ.get("MAILMGR_BASELINE_DIST"):
        from dataclasses import replace

        settings = replace(settings, web_dist=Path(baseline))
    app = create_app(settings)
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host="127.0.0.1",
            port=port,
            log_level="critical",
            access_log=False,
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
            browser = p.chromium.launch(
                headless=True, args=["--disable-lcd-text", "--disable-gpu", "--force-color-profile=srgb"]
            )
            page = browser.new_page(viewport={"width": 1500, "height": 950})
            origin = f"http://127.0.0.1:{port}"
            page.route("**/api/setup", lambda route: route.fulfill(json={"completed": True}))
            page.route(
                "**/api/health", lambda route: route.fulfill(json={"status": "ok", "version": "synthetic"})
            )
            page.route("**/api/builds/current", lambda route: route.fulfill(json={"items": []}))
            page.route(
                "**/api/settings/config",
                lambda route: route.fulfill(json={"config_dir": "C:/synthetic/config", "errors": []}),
            )
            yield page, origin, mid
            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=15)


@pytest.mark.parametrize("width", [390, 1024, 1440])
def test_workspace_and_question_examples(design_screen, width):
    from playwright.sync_api import expect

    page, origin, _ = design_screen
    page.set_viewport_size({"width": width, "height": 820})
    page.goto(origin + "/#mail")
    nav = page.get_by_role("navigation", name="주요 메뉴")
    expect(nav.get_by_role("button", name="메일함")).to_have_attribute("aria-current", "page")
    expect(page.locator(".quick-search")).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    nav.get_by_role("button", name="질문", exact=True).click()
    example = page.locator(".qa-examples button").first
    expect(example).to_be_visible()
    text = example.inner_text()
    example.click()
    field = page.locator("#qa-question")
    expect(field).to_be_focused()
    expect(field).to_have_value(text)
    expect(example).to_be_disabled()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    field.clear()
    expect(example).to_be_enabled()


@pytest.mark.parametrize("width", [390, 1280])
def test_settings_search_opens_only_selected_section(design_screen, width):
    from playwright.sync_api import expect

    page, origin, _ = design_screen
    page.set_viewport_size({"width": width, "height": 860})
    requests = []
    page.on("request", lambda req: requests.append(req.url))
    page.goto(origin + "/#settings")
    expect(page.get_by_role("checkbox", name="외부 이미지 차단")).to_be_enabled()
    assert not any(url.endswith(("/api/reset", "/api/embedding/download")) for url in requests)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.screenshot(path=f".pytest_cache/settings-{width}.png")
    search = page.get_by_role("searchbox", name="설정 검색")
    search.fill("백업")
    expect(page.get_by_role("tab", name="데이터 관리")).to_be_visible()
    expect(page.get_by_role("tabpanel", name="일반")).to_be_visible()
    search.press("Enter")
    expect(page.get_by_role("button", name="가져온 메일 초기화")).to_be_disabled()
    expect(search).to_have_value("")
    search.fill("없는설정")
    expect(page.get_by_text("일치하는 설정이 없습니다.", exact=False)).to_be_visible()
    search.press("Escape")
    expect(search).to_have_value("")


def test_legacy_screen_pixels(design_screen):
    from PIL import Image, ImageChops

    page, origin, mid = design_screen
    phase = os.environ.get("MAILMGR_SCREENSHOT_PHASE", "after")
    if phase != "before" and not (ARTIFACTS / "before/search.png").is_file():
        pytest.skip("비교 기준 필요: f4d3285 빌드로 MAILMGR_SCREENSHOT_PHASE=before 실행")
    target = ARTIFACTS / phase
    target.mkdir(parents=True, exist_ok=True)
    differences = {}
    channel_deltas = {}
    for name, path in [
        ("search", "/#search"),
        ("mailbox", "/#mail"),
        ("viewer", f"/mail/{mid}"),
        ("settings", "/#settings"),
        ("setup", "/#sources"),
    ]:
        if name == "setup":
            page.route("**/api/setup", lambda route: route.fulfill(json={"completed": False}))
        page.goto(origin + path)
        page.wait_for_load_state("networkidle")
        page.evaluate("document.fonts.ready")
        page.screenshot(path=str(target / f"{name}.png"), animations="disabled")
        if phase != "before":
            before = Image.open(ARTIFACTS / "before" / f"{name}.png").convert("RGB")
            after = Image.open(target / f"{name}.png").convert("RGB")
            assert before.size == after.size
            diff = ImageChops.difference(before, after)
            differences[name] = sum(pixel != (0, 0, 0) for pixel in diff.get_flattened_data())
            channel_deltas[name] = max(high for _, high in diff.getextrema())
            diff.save(target / f"{name}-diff.png")
    if differences:
        (target / "pixels.json").write_text(json.dumps(differences), encoding="utf-8")
        # Chromium의 둥근 경계 래스터화에는 채널당 1/255 반올림 흔들림이 있다.
        # 원시 차이 픽셀 수도 보존하고, 그보다 큰 실제 스타일 차이는 실패시킨다.
        (target / "channel-deltas.json").write_text(json.dumps(channel_deltas), encoding="utf-8")
        assert all(value <= 1 for value in channel_deltas.values()), (differences, channel_deltas)


def test_qa_theme_portal_fonts_and_network(design_screen):
    from playwright.sync_api import expect

    page, origin, _ = design_screen
    external = []
    fonts = []
    page.on("request", lambda req: external.append(req.url) if not req.url.startswith(origin + "/") else None)
    page.on("response", lambda res: fonts.append(res.url) if ".woff2" in res.url else None)
    page.add_init_script("""{
      const original = window.matchMedia.bind(window);
      window.themeMediaCalls = 0;
      // The chat sidebar also observes viewport width; count only theme subscriptions.
      window.matchMedia = query => {
        if (query.includes('prefers-color-scheme')) window.themeMediaCalls++;
        return original(query);
      };
    }""")
    page.emulate_media(color_scheme="light")
    page.goto(origin + "/#ask")
    root = page.locator(".qa-root")
    # 저장된 선택이 없으면 라이트다(2026-11-26 e2e: 다른 탭이 모두 밝아 질문 탭만 어두웠다).
    expect(root).to_have_class("qa-root")
    assert page.locator("html").get_attribute("class") is None
    assert page.evaluate("window.themeMediaCalls") == 0
    page.get_by_role("button", name="테마 선택").click()
    page.get_by_role("menuitemradio", name="다크", exact=True).click()
    expect(root).to_have_class("qa-root dark")
    assert root.evaluate("e => getComputedStyle(e).backgroundColor") == "oklch(0.145 0 0)"
    assert root.evaluate("e => getComputedStyle(e).color") == "oklch(0.985 0 0)"
    page.get_by_role("button", name="테마 선택").click()
    menu = root.locator('[data-qa-portal] [role="menu"]')
    expect(menu).to_be_visible()
    assert menu.evaluate("e => getComputedStyle(e).backgroundColor") == "oklch(0.205 0 0)"
    page.get_by_role("menuitemradio", name="라이트", exact=True).click()
    expect(root).to_have_class("qa-root")
    page.reload()
    expect(root).to_have_class("qa-root")
    assert page.evaluate("localStorage.getItem('mailmgr.theme')") == "light"
    assert page.evaluate("window.themeMediaCalls") == 0
    page.get_by_role("button", name="테마 선택").click()
    page.get_by_role("menuitemradio", name="시스템", exact=True).click()
    page.emulate_media(color_scheme="dark")
    expect(root).to_have_class("qa-root dark")
    page.reload()
    expect(root).to_have_class("qa-root dark")
    assert page.evaluate("localStorage.getItem('mailmgr.theme')") == "system"
    assert page.evaluate("window.themeMediaCalls") > 0
    assert page.evaluate(
        """async () => {
          await document.fonts.load('16px "Pretendard Variable"');
          await document.fonts.load('16px "JetBrains Mono"');
          return document.fonts.check('16px "Pretendard Variable"') &&
            document.fonts.check('16px "JetBrains Mono"');
        }"""
    )
    assert len(set(fonts)) == 2
    assert external == []
    assert root.locator("[data-qa-portal]").evaluate(
        """e => {
          for (let p=e.parentElement;p;p=p.parentElement) {
            const s=getComputedStyle(p);
            if (s.overflow==='hidden'||s.transform!=='none'||s.contain!=='none') return false;
          }
          return true;
        }"""
    )
