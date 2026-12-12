"""샘플 사본에서 규칙 만들기·미리보기·저장·화면 안 삭제 확인을 검증한다."""

from __future__ import annotations

import os
import socket
import threading
import time
from pathlib import Path

import pytest
import uvicorn

from mailmgr.app.config import Settings
from mailmgr.app.server import create_app
from mailmgr.core.store import Store

pytestmark = pytest.mark.skipif(os.environ.get("MAILMGR_TEST_BROWSER") != "1", reason="브라우저 옵트인")


def test_create_preview_save_rule(sample_store: Store, tmp_path: Path) -> None:
    sync_api = pytest.importorskip("playwright.sync_api")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    settings = Settings(port=port, data_dir=sample_store.data_dir)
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
    while not server.started and thread.is_alive() and time.monotonic() < until:
        time.sleep(0.01)
    assert server.started
    try:
        with sync_api.sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page(viewport={"width": 1440, "height": 1100})
            page_errors = []
            page.on("pageerror", lambda e: page_errors.append(str(e)))
            page.goto(f"http://127.0.0.1:{port}/#rules")
            page.get_by_role("button", name="새 규칙", exact=True).click()
            page.get_by_label("규칙 이름", exact=True).fill("주간 뉴스레터 기록")
            page.get_by_role("group", name="조건", exact=True).get_by_label(
                "보낸 사람(주소·도메인·이름)", exact=True
            ).check()
            page.get_by_label("조건: 보낸 사람(주소·도메인·이름) 값", exact=True).fill(
                "newsletter@evpt-weekly.example"
            )
            page.get_by_label("기록 전용", exact=True).check()
            page.get_by_role("button", name="미리보기", exact=True).click()
            heading = page.get_by_role("heading", name="조건에 맞는 메일", exact=False)
            heading.wait_for()
            assert "0통" not in heading.inner_text()
            capture = Path(os.environ.get("MAILMGR_RULES_SCREENSHOT", str(tmp_path / "rules-preview.png")))
            capture.parent.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(capture), full_page=True)
            page.get_by_role("button", name="저장", exact=True).click()
            row = page.get_by_role("row").filter(has_text="주간 뉴스레터 기록")
            row.wait_for()
            assert "기록 전용" in row.inner_text()
            row.get_by_role("button", name="지우기", exact=True).click()
            assert row.get_by_role("button", name="삭제 확인", exact=True).is_visible()
            row.get_by_role("button", name="취소", exact=True).click()
            assert row.is_visible()
            assert page_errors == []
            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=15)
