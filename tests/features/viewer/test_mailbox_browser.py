"""실제 메일함 화면: 읽기 창·키보드·주소·빈 상태·외부 요청 차단."""

import os
from pathlib import Path

import pytest
from fastapi import FastAPI

from mailmgr.app.mailbox import mailbox_services
from mailmgr.app.viewer_api import mailbox_router
from mailmgr.app.viewer_settings import save_viewer_settings
from mailmgr.core.config import default_config_store
from mailmgr.features.ingestion.normalize import Normalizer

from ..ingestion.synth import mail, put
from .test_browser import serve_viewer
from .test_viewer import env as env
from .test_viewer import synthetic

pytestmark = pytest.mark.skipif(os.environ.get("MAILMGR_TEST_BROWSER") != "1", reason="브라우저 옵트인")


def test_mailbox_layout_keys_url_empty_and_security(env: tuple, tmp_path: Path) -> None:
    store, cap, scan, folder = env
    save_viewer_settings(default_config_store(), True)
    mid = put(
        cap,
        scan,
        folder,
        synthetic('<p>메일함 본문</p><img src="https://track.test/pixel"><script>parent.pwned=true</script>'),
    )
    Normalizer(store.writer, store.blobs).normalize(mid)
    store.writer.execute("INSERT INTO triage_override VALUES (?,'indexed','now')", (mid,))
    next_mid = put(
        cap,
        scan,
        folder,
        mail(
            "mailbox-next",
            subject="다음 메일",
            sender=("둘째", "second@test"),
            to=[],
            minutes=20,
            html="<p>둘째 메일 본문</p>",
        ),
    )
    Normalizer(store.writer, store.blobs).normalize(next_mid)
    store.writer.execute("INSERT INTO triage_override VALUES (?,'indexed','now')", (next_mid,))

    def configure(app: FastAPI) -> None:
        app.include_router(mailbox_router(lambda: store, mailbox_services))

        @app.get("/api/setup")
        async def setup() -> dict:
            return {"completed": True}

        @app.get("/api/health")
        async def health() -> dict:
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
        page.goto(origin)
        sync_api.expect(page.get_by_role("button", name="메일함", exact=True)).to_have_class("tab active")
        listing = page.get_by_role("listbox", name="메일함 목록")
        sync_api.expect(listing.get_by_role("option").first).to_be_visible()
        sync_api.expect(
            listing.get_by_role("option").first.locator(".mailbox-row-top .mailbox-subject")
        ).to_be_visible()
        first_row = listing.get_by_role("option").first
        sender_box = first_row.get_by_text("둘째", exact=True).bounding_box()
        subject_box = first_row.locator(".mailbox-subject").bounding_box()
        preview_box = first_row.get_by_text("둘째 메일 본문", exact=True).bounding_box()
        assert sender_box["y"] < subject_box["y"] < preview_box["y"], "세 줄을 세로로 훑을 수 있어야 한다"
        date_box = first_row.locator("time").bounding_box()
        assert subject_box["x"] + subject_box["width"] <= date_box["x"]
        assert first_row.locator("time").inner_text().count("-") == 2
        sync_api.expect(page.get_by_text("AI 정리 대기", exact=True)).to_have_count(0)
        listing.focus()
        listing.press("ArrowDown")
        sync_api.expect(page.get_by_role("link", name="따로 열기", exact=True)).to_have_attribute(
            "href", f"/mail/{next_mid}"
        )
        listing.press("ArrowDown")
        sync_api.expect(page.get_by_role("link", name="따로 열기", exact=True)).to_have_attribute(
            "href", f"/mail/{mid}"
        )
        listing.press("ArrowUp")
        sync_api.expect(page.get_by_role("link", name="따로 열기", exact=True)).to_have_attribute(
            "href", f"/mail/{next_mid}"
        )
        listing.press("ArrowDown")
        sync_api.expect(page.locator('iframe[title="메일 본문"]')).to_be_visible()
        sync_api.expect(page.get_by_role("link", name="따로 열기", exact=True)).to_have_attribute(
            "href", f"/mail/{mid}"
        )
        page.wait_for_load_state("networkidle")
        assert external == [] and page.evaluate("window.pwned === undefined")
        assert page.url.endswith(f"#mail/{mid}")
        # 입력칸과 iframe 포커스에서는 목록 키보드 명령을 실행하지 않는다.
        page.get_by_label("빠른 거르기", exact=True).focus()
        page.get_by_label("빠른 거르기", exact=True).press("ArrowUp")
        assert page.url.endswith(f"#mail/{mid}")
        body = page.frame_locator('iframe[title="메일 본문"]').locator("body")
        body.click()
        body.press("ArrowUp")
        assert page.url.endswith(f"#mail/{mid}")
        page.screenshot(path=str(tmp_path / "mailbox-desktop.png"), full_page=True)
        with page.expect_popup() as opened:
            listing.press("Enter")
        opened.value.close()
        page.get_by_label("빠른 거르기", exact=True).fill("제목에 없는 내용")
        sync_api.expect(page.get_by_text("조건에 맞는 메일 없음", exact=False)).to_be_visible()
        page.reload()
        sync_api.expect(page.get_by_label("빠른 거르기", exact=True)).to_have_value("제목에 없는 내용")
        page.get_by_role("button", name="필터 지우기", exact=True).click()
        page.get_by_label("보기 단위").select_option("mail")
        page.reload()
        sync_api.expect(page.get_by_label("보기 단위")).to_have_value("mail")
        page.set_viewport_size({"width": 700, "height": 1000})
        sync_api.expect(listing).not_to_be_visible()
        page.get_by_role("button", name="목록으로", exact=True).click()
        sync_api.expect(listing).to_be_visible()
        listing.get_by_role("option").first.click()
        sync_api.expect(listing).not_to_be_visible()
        sync_api.expect(page.locator('iframe[title="메일 본문"]')).to_be_visible()
        page.screenshot(path=str(tmp_path / "mailbox-mobile.png"), full_page=True)
        page.wait_for_load_state("networkidle")
        assert external == []
        saved = page.request.post(
            f"{origin}/api/settings/mailbox", data={"show_interpretation_pending": True}
        )
        assert saved.ok and saved.json() == {"show_interpretation_pending": True}
        assert page.request.get(f"{origin}/api/mailbox?view=mail").json()["show_interpretation_pending"]
        page.goto(origin + "/?view=mail#mail")
        # 해시만 바꾸는 이동은 같은 문서다. 설정을 API로 바꾼 뒤 다시 읽도록 새로 고친다.
        page.reload()
        sync_api.expect(listing.get_by_role("option")).to_have_count(2)
        sync_api.expect(page.get_by_text("AI 정리 대기", exact=True)).to_have_count(2)
        # 빈 메일함은 API 응답만 대체하고 화면을 검증한다.
        page.route(
            "**/api/mailbox?*",
            lambda route: route.fulfill(
                json={
                    "items": [],
                    "next_cursor": None,
                    "has_mail": False,
                    "show_interpretation_pending": False,
                }
            ),
        )
        page.goto(origin + "/#mail")
        sync_api.expect(page.get_by_text("아직 등재된 메일이 없습니다", exact=False)).to_be_visible()
        sync_api.expect(page.get_by_role("link", name="진행 상황 보기(가져오기)")).to_be_visible()
        browser.close()


def test_mailbox_infinite_scroll_and_expanded_thread(env: tuple) -> None:
    from .test_mailbox import add_mail

    store = env[0]
    with store.batch():
        for mid in range(1, 107):
            add_mail(store, mid, thread=(mid + 1) // 2, restored=True)
        add_mail(store, 107, thread=53, state="excluded", restored=True)
        add_mail(store, 108, thread=53, body=None, restored=True)
        store.writer.execute(
            "INSERT INTO attachment(mail_id,ordinal,filename,method) VALUES (105,0,'시험.pdf','file')"
        )

    def configure(app: FastAPI) -> None:
        app.include_router(mailbox_router(lambda: store, mailbox_services))

        @app.get("/api/setup")
        async def setup() -> dict:
            return {"completed": True}

        @app.get("/api/health")
        async def health() -> dict:
            return {"status": "ok", "version": "test"}

    sync_api = pytest.importorskip("playwright.sync_api")
    with serve_viewer(store, configure=configure) as origin, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1400, "height": 900})
        page.goto(origin + "/#mail")
        listing = page.get_by_role("listbox", name="메일함 목록")
        sync_api.expect(listing.get_by_role("option")).to_have_count(50)
        page.get_by_role("button", name="스레드 펼치기 · 2통").first.click()
        sync_api.expect(listing.get_by_role("option")).to_have_count(52)
        listing.focus()
        listing.press("ArrowDown")
        sync_api.expect(page.get_by_role("link", name="따로 열기", exact=True)).to_have_attribute(
            "href", "/mail/106"
        )
        listing.press("ArrowDown")
        sync_api.expect(page.get_by_role("link", name="따로 열기", exact=True)).to_have_attribute(
            "href", "/mail/105"
        )
        sync_api.expect(page.locator(".thread-list").get_by_text("원본 없음(인용에서 복원)")).to_have_count(2)
        sync_api.expect(page.locator(".thread-list").get_by_role("img", name="첨부 있음")).to_have_count(1)
        listing.evaluate("element => element.scrollTop = element.scrollHeight")
        sync_api.expect(listing.get_by_role("option")).to_have_count(55)
        browser.close()
