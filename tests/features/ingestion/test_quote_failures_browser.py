"""진단 화면의 보기 전환·상세·HTML 비실행을 실제 브라우저로 확인한다."""

import os
from pathlib import Path

import pytest
from fastapi import FastAPI

from mailmgr.app.quote_failures_api import make_router

from ..viewer.test_browser import serve_viewer
from ..viewer.test_viewer import env as env
from .test_quote_failures import capture

pytestmark = pytest.mark.skipif(os.environ.get("MAILMGR_TEST_BROWSER") != "1", reason="브라우저 옵트인")


def test_diagnostics_and_escaped_html(env: tuple, tmp_path: Path) -> None:
    store = env[0]
    mid = capture(env, extra='<img src="https://track.test/pixel"><script>window.pwned=true</script>')
    capture(env, "restored", valid=True)

    def configure(app: FastAPI) -> None:
        app.include_router(make_router(lambda: store))

        @app.get("/api/setup")
        def setup() -> dict:
            return {"completed": True}

        @app.get("/api/health")
        def health() -> dict:
            return {"status": "ok", "version": "test"}

    sync_api = pytest.importorskip("playwright.sync_api")
    with serve_viewer(store, configure=configure) as origin, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        external: list[str] = []

        def network(route: object) -> None:
            if route.request.url.startswith(origin + "/"):
                route.continue_()
            else:
                external.append(route.request.url)
                route.abort()

        page.route("**/*", network)
        page.goto(origin + "/#quote-failures")
        sync_api.expect(page.get_by_role("button", name="파싱 실패", exact=True)).to_have_class("tab active")
        sync_api.expect(page.get_by_role("button", name="전체 1", exact=True)).to_be_visible()
        page.get_by_role("button", name="받는 사람 없음 1", exact=True).click()
        row = page.locator(".quote-diagnostic-row")
        sync_api.expect(row).to_have_count(1)
        row.click()
        panel = page.get_by_label("인용 진단 상세")
        sync_api.expect(panel.get_by_role("link", name="원래 메일 열기")).to_have_attribute(
            "href", f"/mail/{mid}"
        )
        origin_box = panel.get_by_role("region", name="인용을 담은 메일")
        sync_api.expect(origin_box).to_contain_text("받은 편지함")
        sync_api.expect(origin_box.get_by_role("link")).to_have_attribute("href", f"/mail/{mid}")
        panel.get_by_text("원본 메일 HTML", exact=True).click()
        sync_api.expect(panel.locator("details").last.locator("pre")).to_contain_text(
            "<script>window.pwned=true</script>"
        )
        assert page.evaluate("window.pwned") is None
        assert page.locator("img, iframe").count() == 0
        page.screenshot(path=str(tmp_path / "quote-failures-desktop.png"), full_page=True)
        page.get_by_role("button", name="복원된 메일", exact=True).click()
        sync_api.expect(row).to_have_count(1)
        row.click()
        sync_api.expect(panel.get_by_role("heading", name="제목 비교")).to_be_visible()
        sync_api.expect(panel.get_by_role("region", name="인용을 담은 메일")).to_contain_text("받은 편지함")
        sync_api.expect(panel.get_by_text("원본 다시 읽은 제목", exact=True)).to_be_visible()
        sync_api.expect(panel.locator("pre").first).to_contain_text("이어진 제목")
        page.set_viewport_size({"width": 600, "height": 900})
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        page.screenshot(path=str(tmp_path / "quote-failures-mobile.png"), full_page=True)
        assert external == []
        # 초기 구축 전에는 탭과 데이터가 숨겨진다(해시 직접 진입 포함).
        page.route("**/api/setup", lambda route: route.fulfill(json={"completed": False}))
        page.reload()
        sync_api.expect(page.get_by_role("button", name="파싱 실패", exact=True)).to_have_count(0)
        sync_api.expect(page.locator(".quote-diagnostic-row")).to_have_count(0)
        browser.close()
