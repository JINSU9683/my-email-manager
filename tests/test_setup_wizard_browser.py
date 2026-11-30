"""초기 구축 탭을 나갔다 돌아와도 서버의 현재 단계로 마법사를 다시 연다."""

from __future__ import annotations

import os
import socket
import threading
import time
from pathlib import Path

import pytest
import uvicorn

from mailmgr.app.build.api import set_setting
from mailmgr.app.config import Settings
from mailmgr.app.server import create_app
from mailmgr.core.store import Store

pytestmark = pytest.mark.skipif(os.environ.get("MAILMGR_TEST_BROWSER") != "1", reason="브라우저 옵트인")


def test_wizard_reloads_step_when_returning_to_tab(tmp_path: Path) -> None:
    sync_api = pytest.importorskip("playwright.sync_api")
    data = tmp_path / "data"
    Store(data).close()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(
            create_app(Settings(port=port, data_dir=data)),
            host="127.0.0.1",
            port=port,
            log_level="critical",
            access_log=False,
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
            page = browser.new_page()
            page.goto(f"http://127.0.0.1:{port}/#sources")
            page.get_by_role("heading", name="1. 환경 점검", exact=True).wait_for()

            # 페이지를 연 뒤 서버 쪽 진행이 바뀐다(LLM 연결 시험 통과 → 4단계).
            store = Store(data)
            try:
                set_setting(store, "setup.ollama_tested", True)
            finally:
                store.close()

            page.get_by_role("button", name="설정", exact=True).click()
            page.get_by_role("button", name="초기 구축", exact=True).click()
            page.get_by_role("heading", name="4. 가져올 곳", exact=True).wait_for(timeout=5000)
            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=15)
