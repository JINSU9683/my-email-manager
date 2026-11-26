"""서버 없이 빌드된 화면에서 연결 시험의 모델 고르기를 확인한다(초기 구축 설계 "시험할 모델 고르기")."""

from pathlib import Path
from urllib.parse import unquote, urlsplit

import pytest


@pytest.fixture
def screen():
    """run(models, saved)로 화면을 열고 (page, tested)를 돌려준다. 실패해도 브라우저를 닫는다."""
    pytest.importorskip("playwright.sync_api")
    from playwright.sync_api import sync_playwright

    dist = Path(__file__).resolve().parents[1] / "web" / "dist"
    if not (dist / "index.html").is_file():
        pytest.skip("web에서 npm run build 필요")
    with sync_playwright() as playwright:
        if not Path(playwright.chromium.executable_path).is_file():
            pytest.skip("Playwright Chromium 필요")
        with playwright.chromium.launch(headless=True) as browser:

            def run(models: list[str], saved: list[str]):
                endpoint = {
                    "name": "company",
                    "kind": "openai",
                    "base_url": "http://127.0.0.1:9/v1",
                    "rpm": None,
                }
                payloads = {
                    "/api/llm/endpoints": {"items": [endpoint]},
                    "/api/llm/models": {
                        "items": [
                            {"id": i, "endpoint": "company", "model": m, "used_by": []}
                            for i, m in enumerate(saved)
                        ]
                    },
                }
                tested: list[str] = []

                def serve(route):
                    path = unquote(urlsplit(route.request.url).path)
                    if path == "/api/llm/endpoints/company/discover":
                        found = {"ok": True, "detail": "연결 성공", "seconds": 0.1, "models": models}
                        route.fulfill(json=dict(found, listing_supported=True))
                    elif path == "/api/llm/endpoints/company/test":
                        tested.append(route.request.post_data_json["model"])
                        route.fulfill(json={"ok": True, "seconds": 0.1, "detail": ""})
                    elif path.startswith("/api/llm/tests/"):
                        route.fulfill(json={"wait_seconds": None})
                    elif path in payloads:
                        route.fulfill(json=payloads[path])
                    elif path.startswith("/api/"):
                        route.fulfill(status=404, json={"detail": "합성 시험 대상 외 요청"})
                    else:
                        route.fulfill(path=dist / (path.lstrip("/") or "index.html"))

                page = browser.new_page()
                page.set_default_timeout(5000)
                page.route("**/*", serve)
                # 127.0.0.1은 보안 문맥이라 연결 시험이 쓰는 crypto.randomUUID가 있다(실제 앱과 같음).
                page.goto("http://127.0.0.1:9/#settings")
                page.get_by_role("tab", name="LLM 단계", exact=True).click()
                # 화면이 처음 읽기를 마친 뒤 누른다(그 전에 누르면 다시 그려지며 클릭이 사라진다).
                page.wait_for_load_state("networkidle")
                page.get_by_role("button", name="company 연결 시험", exact=True).click()
                page.get_by_text("연결 성공", exact=False).first.wait_for()
                return page, tested

            yield run


@pytest.mark.slow
def test_more_than_five_models_waits_for_selection(screen) -> None:
    from playwright.sync_api import expect

    models = [f"m{i}" for i in range(8)]
    page, tested = screen(models, ["m6"])
    button = page.get_by_role("button", name="선택한 모델 시험(1개)", exact=True)
    button.wait_for()
    assert tested == []  # 고르기 전에는 시험하지 않는다
    expect(page.get_by_role("checkbox", name="m6", exact=True)).to_be_checked()
    page.get_by_role("checkbox", name="m2", exact=True).check()
    page.get_by_role("button", name="선택한 모델 시험(2개)", exact=True).click()
    page.get_by_text("m2 · 성공", exact=False).wait_for()
    page.get_by_text("m6 · 성공", exact=False).wait_for()
    assert sorted(tested) == ["m2", "m6"]
    expect(page.get_by_text("m0 · 시험 안 함", exact=False)).to_be_visible()
    # 시험 뒤에도 다른 모델을 골라 더 시험한다. 앞 결과는 남는다.
    page.get_by_role("checkbox", name="m0", exact=True).check()
    page.get_by_role("button", name="선택한 모델 시험(3개)", exact=True).click()
    page.get_by_text("m0 · 성공", exact=False).wait_for()
    assert tested.count("m0") == 1


@pytest.mark.slow
def test_five_or_fewer_models_are_tested_at_once(screen) -> None:
    models = [f"m{i}" for i in range(5)]
    page, tested = screen(models, [])
    page.get_by_text("모델 5개 중 5개 시험 성공", exact=False).wait_for()
    assert tested == models
