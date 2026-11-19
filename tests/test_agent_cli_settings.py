"""서버 없이 빌드된 화면에서 CLI 단계의 설정 표시와 저장을 확인한다."""

from pathlib import Path
from urllib.parse import urlsplit

import pytest


@pytest.mark.slow
def test_cli_tool_mode_is_readonly_and_preserves_saved_choice():
    pytest.importorskip("playwright.sync_api")
    from playwright.sync_api import expect, sync_playwright

    dist = Path(__file__).resolve().parents[1] / "web" / "dist"
    if not (dist / "index.html").is_file():
        pytest.skip("web에서 npm run build 필요")
    stage = {
        "group": "agent",
        "stage": "qa_main",
        "endpoint": "fake-codex",
        "model": "fake",
        "tool_mode": "json",
        "prompt_path": "fake.md",
        "is_default": True,
        "prompt_version": "1",
        "max_tokens": 512,
        "num_ctx": 16384,
    }
    names = {"fake-codex": "codex_exec", "fake-claude": "claude_cli", "fake-api": "openai"}
    endpoints = [{"name": name, "kind": kind} for name, kind in names.items()]
    models = [{"id": i, "endpoint": name, "model": "fake"} for i, name in enumerate(names)]
    payloads = {
        "/api/llm/endpoints": {"items": endpoints},
        "/api/llm/models": {"items": models},
        "/api/llm/stages": {"items": [stage]},
        "/api/qa/settings": {"limits": {"max_calls": 8, "time_limit_s": 90}, "trace": {"enabled": False}},
        "/api/qa/eval": {"status": "idle"},
    }
    saved = []

    def serve(route):
        path = urlsplit(route.request.url).path
        if path == "/api/llm/stages/qa_main" and route.request.method == "PUT":
            saved.append(route.request.post_data_json)
            stage.update(saved[-1])
            route.fulfill(json=stage)
        elif path.startswith("/api/"):
            if path in payloads:
                route.fulfill(json=payloads[path])
            else:
                route.fulfill(status=404, json={"detail": "합성 시험 대상 외 요청"})
        else:
            route.fulfill(path=dist / (path.lstrip("/") or "index.html"))

    with sync_playwright() as playwright:
        if not Path(playwright.chromium.executable_path).is_file():
            pytest.skip("Playwright Chromium 필요")
        with playwright.chromium.launch(headless=True) as browser:
            page = browser.new_page()
            page.set_default_timeout(5000)
            page.route("**/*", serve)
            page.goto("http://mailmgr.test/#settings")
            page.get_by_role("tab", name="에이전트", exact=True).click()
            mode = page.get_by_role("combobox", name="도구 호출 방식")
            endpoint = page.get_by_role("combobox", name="단계 연결")
            warning = page.get_by_text(
                "CLI 연결은 호출마다 프로그램을 띄워 느립니다. 시간 한도를 넉넉히 두세요", exact=True
            )
            endpoint.select_option("fake-api")
            mode.select_option("native")
            for name in ("fake-codex", "fake-claude"):
                endpoint.select_option(name)
                expect(mode).to_be_disabled()
                expect(mode.locator("option:checked")).to_have_text("CLI 구조화 출력(자동)")
                expect(warning).to_be_visible()
                page.get_by_role("button", name="단계 저장", exact=True).click()
                page.get_by_text("단계를 저장했습니다.", exact=True).wait_for()
                assert saved[-1]["tool_mode"] == "json"
            endpoint.select_option("fake-api")
            expect(mode).to_be_enabled()
            expect(mode).to_have_value("json")
            page.get_by_role("button", name="단계 저장", exact=True).click()
            page.get_by_text("단계를 저장했습니다.", exact=True).wait_for()
            expect(warning).to_be_hidden()
