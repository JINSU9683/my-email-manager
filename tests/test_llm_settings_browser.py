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
        lambda _: LlmGateway(
            credentials, tmp_path / "logs", Recorder("pong"), lambda ep, key: ["tiny-fake", "other-fake"]
        ),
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
            page.get_by_role("button", name="ollama 수정", exact=True).click()
            key = page.get_by_label("API 키", exact=True)
            expect(key).to_have_value("synthetic-key")
            assert key.get_attribute("type") == "text"
            # 연결 시험: 모델 없이 접속·모델 목록 확인 → 모델마다 시험.
            page.get_by_label("주소", exact=True).fill("http://127.0.0.1:9999/v1")
            page.get_by_role("button", name="입력한 연결 시험", exact=True).click()
            page.get_by_text("모델 2개 중 2개 시험 성공", exact=False).wait_for()
            results = page.get_by_role("list", name="모델별 시험 결과")
            expect(results.get_by_text("tiny-fake", exact=True)).to_be_visible()
            assert (
                page.request.get(f"http://127.0.0.1:{port}/api/llm/endpoints").json()["items"][0]["base_url"]
                == "http://127.0.0.1:11434"
            )
            page.get_by_label("단계 선택").select_option("image_summary")
            expect(page.get_by_text("프롬프트 파일:", exact=False)).to_contain_text("image_summary.md")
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
            page.get_by_label("주소", exact=True).fill("https://llm.example.invalid/v1")
            page.get_by_role("button", name="입력한 연결 시험", exact=True).click()
            page.get_by_text("모델 2개 중 2개 시험 성공", exact=False).wait_for()
            page.get_by_role("button", name="연결 저장", exact=True).click()
            page.get_by_text("시험에 성공한 모델 2개를 저장했습니다.", exact=False).wait_for()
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
            expect(errors).to_contain_text("settings.yaml")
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
