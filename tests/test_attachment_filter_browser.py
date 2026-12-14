"""첨부 확장자 거르기 설정과 압축 안 파일 목록 화면 브라우저 시험."""

from __future__ import annotations

import os
import socket
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
import uvicorn

from features.attachments.archive_fixtures import make_zip
from mailmgr.app.assembly import MIGRATIONS
from mailmgr.app.config import Settings
from mailmgr.app.server import create_app
from mailmgr.core.config import ConfigStore
from mailmgr.core.events import MAIL_TRIAGED, publish
from mailmgr.core.file_skip import SKIP_SETTING, skip_rule
from mailmgr.core.jobs import JobRunner, JobState
from mailmgr.core.store import Store, now_utc
from mailmgr.features.attachments.service import EXTRACT, ExtractJob
from mailmgr.features.ingestion.domain.props import PR_BODY, MessageBag, Prop
from mailmgr.features.triage.service import current_state

pytestmark = pytest.mark.skipif(os.environ.get("MAILMGR_TEST_BROWSER") != "1", reason="브라우저 옵트인")


@contextmanager
def _running_server(data_dir: Path, config_dir: Path) -> Iterator[str]:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(
            create_app(Settings(port=port, data_dir=data_dir, config_dir=config_dir)),
            host="127.0.0.1",
            port=port,
            log_level="critical",
            timeout_graceful_shutdown=5,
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
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=15)


def _seed_mail_with_archive(data_dir: Path, config_dir: Path, *, skip_exts: list[str] | None = None) -> int:
    config = ConfigStore(config_dir)
    if skip_exts:
        config.set(SKIP_SETTING, skip_exts)
    store = Store(data_dir, config=config)
    store.migrate(MIGRATIONS)
    now = now_utc()
    try:
        entries = [
            ("docs/report.txt", "안 파일 보고서 본문".encode(), {}),
            ("logs/trace.log", b"skip-log-content", {}),
            ("secret/pw.xlsx", b"enc-bytes", {"encrypted": True}),
            ("d2.txt", b"two", {}),
            ("d3.txt", b"three", {}),
            ("d4.txt", b"four", {}),
            ("d5.txt", b"five", {}),
            ("d6.txt", b"six-not-selected", {}),
        ]
        zbytes = make_zip(entries)
        png_bytes = b"\x89PNG\r\n\x1a\n" + b"img"
        raw_bytes = MessageBag(props={PR_BODY: Prop(0x001F, "메일 본문".encode("utf-16-le"))}).to_bytes()
        raw_hash = store.blobs.put(raw_bytes)
        h_zip = store.blobs.put(zbytes)
        h_png = store.blobs.put(png_bytes)
        with store.batch() as conn:
            cur_raw = conn.execute(
                "INSERT INTO raw_object (format, blob_hash, size, captured_at) VALUES ('pst_props', ?, ?, ?)",
                (raw_hash, len(raw_bytes), now),
            )
            raw_id = int(cur_raw.lastrowid or 0)
            conn.execute(
                "INSERT INTO mail"
                " (id, canonical_raw_id, subject, sender_name, sender_address,"
                " sent_at, received_at, created_at)"
                " VALUES (1, ?, '압축 자료 공유', '홍길동', 'hong@example.test',"
                " '2026-12-10T01:00:00Z', '2026-12-10T01:00:00Z', ?)",
                (raw_id, now),
            )
            conn.execute(
                "INSERT INTO mail_body (mail_id, body_source, new_body_md, signature_md, normalizer_version)"
                " VALUES (1, 'plain', '메일 본문', '', 1)"
            )
            conn.execute(
                "INSERT INTO triage_result (mail_id, state, decided_by, decided_at)"
                " VALUES (1, 'indexed', 'rule', ?)",
                (now,),
            )
            cur_zip = conn.execute(
                "INSERT INTO attachment"
                " (mail_id, ordinal, filename, mime, size, blob_hash, method, is_inline)"
                " VALUES (1, 0, '자료.zip', 'application/zip', ?, ?, 'file', 0)",
                (len(zbytes), h_zip),
            )
            zip_aid = int(cur_zip.lastrowid or 0)
            conn.execute(
                "INSERT INTO attachment"
                " (mail_id, ordinal, filename, mime, size, blob_hash, method, is_inline)"
                " VALUES (1, 1, '사진.png', 'image/png', ?, ?, 'file', 0)",
                (len(png_bytes), h_png),
            )
            publish(conn, MAIL_TRIAGED, {"mail_id": 1})

        runner = JobRunner(store, {EXTRACT: ExtractJob(store.blobs, current_state, skip=skip_rule(config))})
        assert runner.run(runner.submit(EXTRACT)) == JobState.DONE
        return zip_aid
    finally:
        store.close()


def test_attachment_filter_settings_wizard_and_save_reload(tmp_path: Path) -> None:
    sync_api = pytest.importorskip("playwright.sync_api")
    data_dir = tmp_path / "data"
    config_dir = tmp_path / "config"
    _seed_mail_with_archive(data_dir, config_dir)

    with _running_server(data_dir, config_dir) as base_url, sync_api.sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        page.set_default_timeout(5000)

        # 마법사 1단계에 거르기 설정 카드가 보인다.
        page.goto(f"{base_url}/#sources")
        page.get_by_role("heading", name="1. 환경 점검", exact=True).wait_for()
        wizard_card = page.locator("section.card", has_text="색인에서 뺄 첨부 형식")
        wizard_card.wait_for()

        # 설정 → 일반에서 png 체크 + 직접 입력 dwg 저장 뒤 문구와 수 확인.
        page.get_by_role("button", name="설정", exact=True).click()
        settings_card = page.locator("section.card", has_text="색인에서 뺄 첨부 형식")
        settings_card.wait_for()
        png_box = settings_card.get_by_label("png", exact=False)
        png_box.check()
        custom_input = settings_card.get_by_label("직접 입력", exact=False)
        custom_input.fill("dwg")
        settings_card.get_by_role("button", name="저장", exact=True).click()

        status = settings_card.get_by_role("status")
        status.wait_for()
        status_text = status.inner_text()
        assert "다음 가져오기·색인 때 적용" in status_text
        assert "1" in status_text

        # 새로고침 뒤에도 저장된 값이 유지된다.
        page.reload()
        page.get_by_role("button", name="설정", exact=True).click()
        reloaded_card = page.locator("section.card", has_text="색인에서 뺄 첨부 형식")
        reloaded_card.wait_for()
        assert reloaded_card.get_by_label("png", exact=False).is_checked()
        assert "dwg" in reloaded_card.get_by_label("직접 입력", exact=False).input_value()
        browser.close()


def test_viewer_archive_expand_status_download_and_text(tmp_path: Path) -> None:
    sync_api = pytest.importorskip("playwright.sync_api")
    data_dir = tmp_path / "data"
    config_dir = tmp_path / "config"
    zip_aid = _seed_mail_with_archive(data_dir, config_dir, skip_exts=["log"])

    with _running_server(data_dir, config_dir) as base_url, sync_api.sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        page.set_default_timeout(5000)

        page.goto(f"{base_url}/mail/1")
        page.get_by_role("heading", name="압축 자료 공유").wait_for()

        # 기본은 접혀 있다가 펼치기 버튼을 누르면 안 파일 목록이 보인다.
        toggle = page.get_by_role("button", name="압축 안 파일", exact=False)
        toggle.wait_for()
        assert page.locator(".archive-members").count() == 0
        toggle.click()

        members = page.locator(".archive-members")
        members.wait_for()

        row_ok = members.locator("li", has_text="docs/report.txt")
        row_ok.wait_for()
        assert row_ok.get_by_role("link", name="받기").get_attribute("href") == (
            f"/api/mails/1/attachments/{zip_aid}/members/0"
        )
        row_ok.get_by_role("button", name="글자").click()
        page.locator(".archive-member-text").wait_for()
        assert "안 파일 보고서 본문" in page.locator(".archive-member-text").inner_text()

        row_skip = members.locator("li", has_text="logs/trace.log")
        assert "색인에서 뺀 형식" in row_skip.inner_text()
        assert row_skip.get_by_role("link", name="받기").count() == 1

        row_enc = members.locator("li", has_text="secret/pw.xlsx")
        assert "암호 걸림" in row_enc.inner_text()
        assert row_enc.get_by_role("link", name="받기").count() == 0

        row_nsel = members.locator("li", has_text="d6.txt")
        assert "압축 안 처리 수 넘음" in row_nsel.inner_text()
        assert row_nsel.get_by_role("link", name="받기").count() == 1
        browser.close()
