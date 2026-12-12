"""격리 포트·합성 DB·가짜 게이트웨이로 설정 탭과 마법사의 공유 연결 화면 검증."""

import base64
import os
import socket
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest
import uvicorn

from core.test_llm import Recorder
from mailmgr.app.assembly import open_store
from mailmgr.app.config import Settings
from mailmgr.app.server import create_app
from mailmgr.core.config import default_config_store
from mailmgr.core.llm import LlmGateway, MemoryCredentialStore, load_endpoint, save_endpoint

pytestmark = pytest.mark.skipif(os.environ.get("MAILMGR_TEST_BROWSER") != "1", reason="브라우저 옵트인")


def test_llm_tab_lists_thread_card_stage(tmp_path: Path) -> None:
    from playwright.sync_api import expect, sync_playwright

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(
            create_app(Settings(data_dir=tmp_path / "data", port=port)),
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
            try:
                page = browser.new_page()
                page.goto(f"http://127.0.0.1:{port}/#settings")
                page.get_by_role("tab", name="LLM 단계", exact=True).click()
                select = page.get_by_label("단계 선택")
                expect(select.locator('option[value="thread_card"]')).to_have_text("스레드 카드")
                expect(select.locator('option[value="thread_card_detail"]')).to_have_text("스레드 카드 상세")
                select.select_option("thread_card")
                expect(page.get_by_text("프롬프트 파일:", exact=False)).to_contain_text("thread_card.md")
                expect(page.get_by_label("시스템 프롬프트", exact=True)).not_to_have_value("")
            finally:
                browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=15)


def test_llm_settings_draft_prompt_history_and_shared_wizard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from playwright.sync_api import expect, sync_playwright

    import mailmgr.app.build.api as api

    credentials = MemoryCredentialStore()
    credentials.set("ollama", "synthetic-key")
    monkeypatch.setattr(api, "WindowsCredentialStore", lambda: credentials)
    monkeypatch.setattr(api, "cached_model", lambda _: True)
    monkeypatch.setattr(
        api,
        "gateway",
        lambda _: LlmGateway(credentials, Recorder("pong"), lambda ep, key: ["tiny-fake", "other-fake"]),
    )
    data = tmp_path / "data"
    store = open_store(data)
    with store.batch() as conn:
        save_endpoint(store.config, replace(load_endpoint(store.config, "ollama"), credential_name="ollama"))
        conn.execute("INSERT INTO setting VALUES('embedding.model','\"fake\"')")
    store.close()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(
            create_app(Settings(data_dir=data, port=port)),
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
            page = browser.new_page(viewport={"width": 1440, "height": 1100})
            page.goto(f"http://127.0.0.1:{port}/#settings")
            page.get_by_role("tab", name="LLM 단계", exact=True).click()
            stages = page.request.get(f"http://127.0.0.1:{port}/api/llm/stages").json()["items"]
            agents = [s for s in stages if s["group"] == "agent"]
            assert len(agents) == 9 and all(s["tool_mode"] == "native" for s in agents)
            options = page.get_by_label("단계 선택").locator("option")
            assert {s["stage"] for s in agents}.isdisjoint(
                options.evaluate_all("els => els.map(e => e.value)")
            )
            page.get_by_role("button", name="ollama 수정", exact=True).click()
            key = page.get_by_label("API 키", exact=True)
            expect(page.get_by_label("분당 요청 수(비우면 제한 없음)", exact=True)).to_have_value("")
            expect(key).to_have_value("synthetic-key")
            assert key.get_attribute("type") == "text"
            # 연결 시험: 모델 없이 접속·모델 목록 확인 → 모델마다 시험.
            page.get_by_label("주소", exact=True).fill("http://127.0.0.1:9999/v1")
            page.get_by_role("button", name="입력한 연결 시험", exact=True).click()
            page.get_by_text("모델 2개 중 2개 시험 성공", exact=False).wait_for()
            results = page.get_by_role("list", name="모델별 시험 결과")
            expect(results.get_by_text("tiny-fake", exact=True)).to_be_visible()
            endpoints = page.request.get(f"http://127.0.0.1:{port}/api/llm/endpoints").json()["items"]
            assert next(e for e in endpoints if e["name"] == "ollama")["base_url"] == "http://127.0.0.1:11434"
            page.get_by_label("단계 선택").select_option("image_summary")
            expect(page.get_by_text("프롬프트 파일:", exact=False)).to_contain_text("image_summary.md")
            # 설정 화면의 설명은 (i)를 눌러야 보인다(2026-12-01 사용자 결정).
            page.locator("p", has_text="프롬프트 파일:").get_by_role("button", name="설명").click()
            expect(
                page.get_by_text("편집기에서 직접 고쳐도 다음 호출부터 쓰입니다.", exact=True)
            ).to_be_visible()
            prompt = page.get_by_label("시스템 프롬프트", exact=True)
            original = prompt.input_value()
            prompt.fill("변경된 이미지 요약 지시")
            page.get_by_role("button", name="단계 저장", exact=True).click()
            page.get_by_text("단계를 저장했습니다.", exact=True).wait_for()
            page.get_by_role("button", name="변경 이력", exact=True).click()
            page.locator(".llm-history summary").first.click()
            page.get_by_text("변경된 이미지 요약 지시", exact=False).last.wait_for()
            capture = Path(".pytest_cache/d-llm-settings.png")
            capture.parent.mkdir(exist_ok=True)
            page.screenshot(path=str(capture), full_page=True)
            page.get_by_role("button", name="프롬프트 기본값 되돌리기", exact=True).click()
            page.get_by_text("기본 프롬프트로 되돌렸습니다.", exact=True).wait_for()
            assert prompt.input_value() == original
            # 입력 검사로 거부되면 칸과 이유가 보인다(일반 문구가 아니다).
            page.get_by_label("이름", exact=True).fill("gpt-4.1")
            page.get_by_role("button", name="연결 저장", exact=True).click()
            page.get_by_text("이름: 글자·숫자·_·-만 64자까지", exact=False).wait_for()
            # 사내 연결: 시험 → 저장하면 시험에 성공한 모델이 모델 목록에 들어간다.
            page.get_by_label("이름", exact=True).fill("company")
            page.get_by_label("분당 요청 수(비우면 제한 없음)", exact=True).fill("10000")
            page.get_by_label("주소", exact=True).fill("https://llm.example.invalid/v1")
            page.get_by_role("button", name="입력한 연결 시험", exact=True).click()
            page.get_by_text("모델 2개 중 2개 시험 성공", exact=False).wait_for()
            page.get_by_role("button", name="연결 저장", exact=True).click()
            page.get_by_text("시험에 성공한 모델 2개를 저장했습니다.", exact=False).wait_for()
            expect(page.get_by_text("분당 10000회", exact=False)).to_be_visible()
            models = page.get_by_role("region", name="모델 목록")
            expect(models.get_by_text("company / tiny-fake", exact=True)).to_be_visible()
            # 단계: 연결을 고르면 그 연결의 모델만 고를 수 있고, 토큰 값도 저장한다.
            page.get_by_label("단계 연결").select_option("company")
            page.get_by_label("단계 모델").select_option("other-fake")
            page.get_by_label("문맥 길이(토큰)", exact=False).fill("8192")
            page.get_by_label("출력 최대 토큰", exact=False).fill("1024")
            page.get_by_role("button", name="단계 저장", exact=True).click()
            page.get_by_text("단계를 저장했습니다.", exact=True).wait_for()
            stages = page.request.get(f"http://127.0.0.1:{port}/api/llm/stages").json()["items"]
            saved = next(s for s in stages if s["stage"] == "image_summary")
            assert (saved["endpoint"], saved["model"], saved["num_ctx"], saved["max_tokens"]) == (
                "company",
                "other-fake",
                8192,
                1024,
            )
            page.reload()
            page.get_by_role("tab", name="LLM 단계", exact=True).click()
            expect(page.get_by_role("button", name="company / other-fake 삭제", exact=True)).to_be_disabled()
            page.screenshot(path=".pytest_cache/llm-model-list.png", full_page=True)
            # 단계가 쓰는 연결은 지우지 않고, 쓰지 않게 바꾸면 지워진다.
            page.get_by_role("button", name="company 삭제", exact=True).click()
            page.get_by_text(
                "이 연결을 쓰는 단계가 있어 지울 수 없습니다: 이미지 요약", exact=False
            ).wait_for()
            page.get_by_label("단계 연결").select_option("ollama")
            page.get_by_role("button", name="단계 저장", exact=True).click()
            page.get_by_text("단계를 저장했습니다.", exact=True).wait_for()
            page.get_by_role("button", name="company 삭제", exact=True).click()
            page.get_by_text("company 연결을 지웠습니다.", exact=True).wait_for()
            expect(models.get_by_text("company / tiny-fake", exact=True)).to_have_count(0)
            page.screenshot(path=".pytest_cache/llm-model-list.png", full_page=True)
            # Gemini 선택 시 기본 주소, 차단 옵션 제거, 모델 시험·저장·단계 선택.
            page.get_by_label("방식", exact=False).select_option("gemini")
            expect(page.get_by_label("주소", exact=True)).to_have_value(
                "https://generativelanguage.googleapis.com/v1beta/openai"
            )
            company = page.get_by_label("회사 메일 전송 허용", exact=False)
            expect(company).to_have_count(0)
            page.get_by_label("이름", exact=True).fill("gemini")
            page.get_by_label("API 키", exact=True).fill("fake-gemini-key")
            page.get_by_role("button", name="입력한 연결 시험", exact=True).click()
            page.get_by_text("모델 2개 중 2개 시험 성공", exact=False).wait_for()
            page.get_by_role("button", name="연결 저장", exact=True).click()
            page.get_by_text("시험에 성공한 모델 2개를 저장했습니다.", exact=False).wait_for()
            page.get_by_label("단계 연결").select_option("gemini")
            page.get_by_label("단계 모델").select_option("tiny-fake")
            page.get_by_role("button", name="단계 저장", exact=True).click()
            page.get_by_text("단계를 저장했습니다.", exact=True).wait_for()
            page.reload()
            page.get_by_role("tab", name="LLM 단계", exact=True).click()
            expect(page.get_by_label("단계 연결")).to_have_value("gemini")
            page.screenshot(path=".pytest_cache/gemini-settings.png", full_page=True)
            page.get_by_role("button", name="초기 구축", exact=True).click()
            page.get_by_role("heading", name="3. LLM 연결", exact=True).wait_for()
            page.get_by_role("button", name="ollama 수정", exact=True).click()
            expect(page.get_by_label("API 키", exact=True)).to_have_value("synthetic-key")
            expect(page.get_by_label("분당 요청 수(비우면 제한 없음)", exact=True)).to_be_visible()
            page.screenshot(path=".pytest_cache/d-llm-wizard.png", full_page=True)
            page.route(
                "**/api/mails/777/images/test",
                lambda route: route.fulfill(
                    body=base64.b64decode(
                        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a/p8AAAAASUVORK5CYII="
                    ),
                    content_type="image/png",
                ),
            )
            page.route(
                "**/api/mails/777",
                lambda route: route.fulfill(
                    json={
                        "id": 777,
                        "subject": "합성 측정 메일",
                        "sender_name": "시험",
                        "sender_address": "test@example.invalid",
                        "sent_at": None,
                        "received_at": None,
                        "restored": False,
                        "status": "indexed",
                        "recipients": [],
                        "categories": [],
                        "copies": [],
                        "thread": [],
                        "body_url": "/api/mails/777/body",
                        "external_images": 0,
                        "external_allowed": False,
                        "summary": None,
                        "interpretation_url": None,
                        "attachments": [
                            {
                                "id": 1,
                                "filename": "scope.png",
                                "size": 100,
                                "mime": "image/png",
                                "inline": True,
                                "blob_hash": "a" * 64,
                                "url": "/api/mails/777/images/test",
                                "text_url": None,
                                "open_url": None,
                                "summary": "측정된 공진 주파수는 10kHz다.",
                            }
                        ],
                    }
                ),
            )
            page.route(
                "**/api/mails/777/body*",
                lambda route: route.fulfill(body="<p>합성 측정 자료</p>", content_type="text/html"),
            )
            page.goto(f"http://127.0.0.1:{port}/mail/777")
            page.get_by_text("측정된 공진 주파수는 10kHz다.", exact=True).wait_for()
            page.screenshot(path=".pytest_cache/d-image-summary.png", full_page=True)
            page.set_viewport_size({"width": 640, "height": 950})
            page.goto(f"http://127.0.0.1:{port}/#settings")
            page.get_by_role("tab", name="LLM 단계", exact=True).click()
            page.get_by_label("시스템 프롬프트", exact=True).wait_for()
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
            page.screenshot(path=".pytest_cache/d-llm-mobile.png", full_page=True)
            # 깨진 설정은 서버·편집기 파일을 보존하고 배지에서 오류 위치로 이동한다.
            broken = "version: 1\nviewer:\n  block_external_images: 잘못된 값\n"
            config = default_config_store()
            config.path("settings.yaml").write_text(broken, encoding="utf-8")
            badge = page.get_by_role("button", name="설정 파일 오류", exact=True)
            expect(badge).to_be_visible(timeout=10000)
            badge.click()
            errors = page.get_by_role("region", name="설정 파일 상태")
            # 이 칸은 5초마다 다시 읽으므로 배지보다 최대 5초 늦다.
            expect(errors).to_contain_text("settings.yaml", timeout=10000)
            expect(errors).to_contain_text("3줄")
            response = page.request.post(
                f"http://127.0.0.1:{port}/api/settings/viewer", data={"block_external_images": True}
            )
            assert response.status == 409
            assert config.path("settings.yaml").read_text(encoding="utf-8") == broken
            page.screenshot(path=".pytest_cache/settings-file-errors.png", full_page=True)
            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=15)


def test_connection_rpm_wait_countdown_stop_and_build_wait_display(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from playwright.sync_api import expect, sync_playwright

    import mailmgr.app.build.api as api
    from core.test_llm_rate_limit import Clock, Factory
    from mailmgr.app import server as server_module
    from mailmgr.app.build.worker import BuildWorker

    release = threading.Event()
    clock = Clock()
    factory = Factory(clock)
    listing: list[float] = []
    limiter = clock.limiter()

    def sleep(seconds: float) -> None:
        if release.wait(0.01):
            clock.sleep(seconds)

    limiter.sleep = sleep

    def models(*_: object) -> list[str]:
        listing.append(clock.now)
        return ["fake-a", "fake-b", "fake-c"]

    monkeypatch.setattr(server_module.SearchRuntime, "start_warmup", lambda _: None)
    monkeypatch.setattr(BuildWorker, "run_next", lambda *_: False)
    gw = LlmGateway(MemoryCredentialStore(), factory, models, rate_limiter=limiter)
    monkeypatch.setattr(api, "gateway", lambda _: gw)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    data = tmp_path / "data"
    completed_store = open_store(data)
    with completed_store.batch() as conn:
        conn.execute("INSERT INTO setting VALUES('setup.completed_at','\"2026-11-13\"')")
    completed_store.close()
    server = uvicorn.Server(
        uvicorn.Config(
            create_app(Settings(data_dir=data, port=port)),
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
    captures = Path("graphify-out/rpm-i")
    captures.mkdir(parents=True, exist_ok=True)
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page(viewport={"width": 1440, "height": 1100})
            page.goto(f"http://127.0.0.1:{port}/#settings")
            page.get_by_role("tab", name="LLM 단계", exact=True).click()
            rpm = page.get_by_label("분당 요청 수(비우면 제한 없음)", exact=True)
            expect(rpm).to_have_value("")
            page.get_by_label("이름", exact=True).fill("rpm-two")
            page.get_by_label("주소", exact=True).fill("https://llm.example.invalid/v1")
            rpm.fill("0")
            page.get_by_role("button", name="연결 저장", exact=True).click()
            page.get_by_text(
                "분당 요청 수: 1~10000 사이의 정수를 입력하거나 비워 두세요", exact=False
            ).wait_for()
            rpm.fill("2")
            page.get_by_role("button", name="연결 저장", exact=True).click()
            page.get_by_text("연결을 저장했습니다.", exact=False).wait_for()
            expect(page.get_by_text("분당 2회", exact=False)).to_be_visible()
            page.get_by_role("button", name="rpm-two 연결 시험", exact=True).click()
            wait = page.get_by_text("요청 한도 대기", exact=False)
            expect(wait).to_contain_text("60초", timeout=10000)
            page.screenshot(path=str(captures / "connection-wait.png"), full_page=True)
            release.set()
            page.get_by_text("모델 3개 중 3개 시험 성공", exact=False).wait_for()
            assert len(factory.sent) == 3
            stamps = sorted(listing + factory.sent)
            assert all(sum(end - 60 < stamp <= end for stamp in stamps) <= 2 for end in stamps)
            # 모델 목록의 개별 연결 시험도 같은 대기 표시와 중지를 제공한다.
            release.clear()
            page.get_by_role("button", name="시험에 성공한 모델 3개를 목록에 저장", exact=True).click()
            page.get_by_role("button", name="rpm-two / fake-a 연결 시험", exact=True).click()
            expect(wait).to_contain_text("60초", timeout=10000)
            page.get_by_role("button", name="모델 시험 중지", exact=True).click()
            expect(wait).to_have_count(0)
            assert len(factory.sent) == 3
            # 저장 전 폼의 RPM도 지키며, 대기 중 중지하면 나머지 모델을 보내지 않는다.
            release.clear()
            # "연결 저장"은 입력 칸을 비운다(2026-11-26 e497147). 저장 전 폼을 다시 채운다.
            page.get_by_label("이름", exact=True).fill("rpm-stop")
            page.get_by_label("주소", exact=True).fill("https://llm.example.invalid/v1")
            rpm.fill("2")
            page.get_by_role("button", name="입력한 연결 시험", exact=True).click()
            expect(wait).to_contain_text("60초", timeout=10000)
            page.get_by_role("button", name="시험 중지", exact=True).click()
            page.get_by_text("(중지함)", exact=False).wait_for()
            assert len(factory.sent) == 4
            expect(page.get_by_text("fake-c", exact=True)).to_be_visible()
            expect(
                page.get_by_role("list", name="모델별 시험 결과").locator("li").filter(has_text="fake-c")
            ).to_contain_text("중지함")
            page.screenshot(path=str(captures / "connection-stopped.png"), full_page=True)
            # 서버가 반환한 현재 단계 대기 초가 기존 적재 표에 보인다.
            page.route(
                "**/api/builds/current",
                lambda route: route.fulfill(
                    json={
                        "items": [],
                        "stages": [
                            {
                                "kind": "triage.classify",
                                "state": "running",
                                "processed": 2,
                                "cumulative": 2,
                                "last_at": None,
                                "error": None,
                                "rate_wait_seconds": 23,
                            }
                        ],
                        "recent_errors": [],
                        "hourly_skipped": None,
                    }
                ),
            )
            page.goto(f"http://127.0.0.1:{port}/#sources")
            table = page.get_by_role("table", name="가져오기 단계 진행")
            expect(table).to_contain_text("요청 한도 대기 23초")
            page.screenshot(path=str(captures / "build-wait.png"), full_page=True)
            browser.close()
    finally:
        release.set()
        server.should_exit = True
        thread.join(timeout=15)
