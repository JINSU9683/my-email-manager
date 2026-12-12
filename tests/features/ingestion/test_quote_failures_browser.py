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
        page.get_by_role("button", name="보낸 시각 없음 1", exact=True).click()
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
        # 진단 파일은 글자 파일로 내려받는다(열어도 HTML이 실행되지 않음).
        with page.expect_download() as info:
            panel.get_by_role("button", name="실패 부분 받기", exact=True).click()
        assert info.value.suggested_filename == f"quote-failure-{mid}-1.txt"
        report = Path(info.value.path()).read_text(encoding="utf-8-sig")
        assert "찾은 방법: 인용 표시 요소 시작" in report
        assert "===== 실패 지점부터" in report and "divRplyFwdMsg" in report
        assert "===== 정규화한 인용 본문 =====" in report
        with page.expect_download() as info:
            panel.get_by_role("button", name="원본 HTML 전체 받기", exact=True).click()
        assert info.value.suggested_filename == f"mail-{mid}-source.txt"
        source = Path(info.value.path()).read_text(encoding="utf-8-sig")
        assert "<script>window.pwned=true</script>" in source
        assert page.evaluate("window.pwned") is None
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


def test_reparse_button_progress_result_and_refresh(
    env: tuple, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading
    from datetime import UTC

    from mailmgr.app.build.worker import BuildWorker
    from mailmgr.app.config import Settings
    from mailmgr.features.ingestion.normalize import NORMALIZE, NormalizeJob, Normalizer

    from .synth import mail, put
    from .test_quote_reparse import fixed_parser

    store, cap, scan, folder = env
    fixed = capture(env)  # 고친 파서로 시각을 읽게 되는 인용
    still = put(
        cap,
        scan,
        folder,
        mail(
            "still",
            subject="RE: 남는 실패",
            sender=("부모", "parent@test"),
            to=[],
            minutes=5,
            html='<p>새 본문</p><div id="divRplyFwdMsg">From: other@test<br>'
            "Sent: 알 수 없는 시각<br>Subject: 남는 제목</div>"
            "<p>인용</p>",
        ),
    )
    Normalizer(store.writer, store.blobs).normalize(still)
    store.writer.commit()
    gate = threading.Event()

    class Gated(NormalizeJob):
        def run_batch(self, ctx, cursor):  # type: ignore[no-untyped-def]
            if cursor is not None and "reparse_mail_ids" in ctx.params:
                gate.wait(30)  # 첫 메일을 저장한 뒤 화면이 진행을 보일 때까지 기다린다
            return super().run_batch(ctx, cursor)

    worker = BuildWorker(
        Settings(data_dir=store.data_dir, config_dir=tmp_path / "worker-config"),
        lambda source, _: {NORMALIZE: Gated(source.blobs, batch_size=1, local_tz=UTC)},
    )
    fixed_parser(monkeypatch)

    def configure(app: FastAPI) -> None:
        app.include_router(make_router(lambda: store, lambda: worker))

        @app.get("/api/setup")
        def setup() -> dict:
            return {"completed": True}

        @app.get("/api/health")
        def health() -> dict:
            return {"status": "ok", "version": "test"}

    sync_api = pytest.importorskip("playwright.sync_api")
    worker.start()
    try:
        with serve_viewer(store, configure=configure) as origin, sync_api.sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            page = browser.new_page(viewport={"width": 1440, "height": 1000})
            page.goto(origin + "/#quote-failures")
            sync_api.expect(page.get_by_text("대상 메일 2통", exact=True)).to_be_visible()
            page.get_by_role("button", name="다시 파싱", exact=True).click()
            status = page.locator(".reparse-status")
            sync_api.expect(status).to_have_text("다시 파싱 중 · 1/2통", timeout=15000)
            sync_api.expect(page.get_by_role("button", name="다시 파싱", exact=True)).to_be_disabled()
            page.screenshot(path=str(tmp_path / "quote-reparse-progress.png"), full_page=True)
            gate.set()
            sync_api.expect(status).to_have_text(
                "다시 파싱 2통 · 복원 또는 연결 1통 · 여전히 실패 1통 · 오류 0통", timeout=15000
            )
            # 끝나면 목록을 새로 읽는다. 여전히 실패한 메일만 남는다.
            sync_api.expect(page.get_by_role("button", name="전체 1", exact=True)).to_be_visible()
            row = page.locator(".quote-diagnostic-row")
            sync_api.expect(row).to_have_count(1)
            sync_api.expect(row).to_contain_text("남는 실패")
            row.click()
            page.get_by_role("button", name="이 메일 다시 파싱", exact=True).click()
            sync_api.expect(status).to_have_text(
                "다시 파싱 1통 · 복원 또는 연결 0통 · 여전히 실패 1통 · 오류 0통", timeout=15000
            )
            sync_api.expect(row).to_have_count(1)
            page.screenshot(path=str(tmp_path / "quote-reparse-done.png"), full_page=True)
            browser.close()
    finally:
        gate.set()
        worker.close()
    assert (
        store.writer.execute(
            "SELECT count(*) FROM body_block WHERE mail_id=? AND kind='quote' AND quoted_mail_id IS NULL",
            (fixed,),
        ).fetchone()[0]
        == 0
    )
