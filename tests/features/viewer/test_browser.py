"""옵트인 실제 브라우저 시험. 외부 이미지 요청은 전부 가로채고 원격 통신하지 않는다."""

from __future__ import annotations

import base64
import os
import re
import socket
import struct
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from mailmgr.app.viewer_settings import save_viewer_settings
from mailmgr.core.config import default_config_store
from mailmgr.core.store import Store
from mailmgr.features.ingestion.domain.props import (
    PR_ATTACH_LONG_FILENAME,
    PR_ATTACH_METHOD,
    PR_ATTACH_MIME_TAG,
    PT_LONG,
    AttachmentBag,
    Prop,
)

from ..ingestion.synth import put, u
from .test_viewer import env as env
from .test_viewer import synthetic, viewer_app

pytestmark = pytest.mark.skipif(os.environ.get("MAILMGR_TEST_BROWSER") != "1", reason="브라우저 옵트인")
WEB_DIST = Path(__file__).resolve().parents[3] / "web/dist"
PIXEL = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a/p8AAAAASUVORK5CYII="
)


def preview_pdf() -> bytes:
    stream = b"BT /F1 18 Tf 20 120 Td (PDF preview) Tj ET"
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 180] /Contents 4 0 R"
        b" /Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    content = b"%PDF-1.4\n"
    offsets = [0]
    for number, obj in enumerate(objects, 1):
        offsets.append(len(content))
        content += f"{number} 0 obj\n".encode() + obj + b"\nendobj\n"
    xref = len(content)
    content += b"xref\n0 6\n0000000000 65535 f \n"
    content += b"".join(f"{offset:010d} 00000 n \n".encode() for offset in offsets[1:])
    return content + f"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()


@pytest.fixture
def browser_server(env: tuple) -> Iterator[tuple[str, int]]:
    store, cap, scan, folder = env
    image = AttachmentBag(
        {
            PR_ATTACH_LONG_FILENAME: u("preview.png"),
            PR_ATTACH_MIME_TAG: u("image/png"),
            PR_ATTACH_METHOD: Prop(PT_LONG, struct.pack("<i", 1)),
        },
        blob_hash=store.blobs.put(PIXEL),
        size=len(PIXEL),
    )
    pdf = AttachmentBag(
        {
            PR_ATTACH_LONG_FILENAME: u("preview.pdf"),
            PR_ATTACH_MIME_TAG: u("application/pdf"),
            PR_ATTACH_METHOD: Prop(PT_LONG, struct.pack("<i", 1)),
        },
        blob_hash=store.blobs.put(preview_pdf()),
        size=len(preview_pdf()),
    )
    mid = put(
        cap,
        scan,
        folder,
        synthetic(
            """<style>td{background:url(https://track.test/css)}</style>
      <table><tr><td>근거 문장입니다.</td><td>둘째 칸</td></tr></table>
      <img src="https://track.test/pixel"><script>parent.pwned=true;fetch('https://track.test/script')</script>
      <img src="http://track.test/plain">
      <img onerror="parent.pwned=true" src="javascript:alert(1)">
      <iframe src="https://track.test/frame"></iframe>""",
            attachments=[image, pdf],
        ),
    )
    with serve_viewer(
        store,
        evidence={
            "text": "없는 문장입니다.\n근거 문장입니다.",
            "part": "mail_body",
            "attachment_id": None,
            "blob_hash": None,
        },
    ) as origin:
        yield origin, mid


@contextmanager
def serve_viewer(
    store: Store, evidence: dict | None = None, configure: Callable[[FastAPI], None] | None = None
) -> Iterator[str]:
    if not (WEB_DIST / "index.html").is_file():
        pytest.fail("브라우저 시험 전에 cd web && npm run build 필요")
    app = viewer_app(store, evidence=evidence)
    if configure:
        configure(app)

    @app.get("/mail/{mid}")
    async def page(mid: int) -> FileResponse:
        return FileResponse(WEB_DIST / "index.html")

    app.mount("/", StaticFiles(directory=WEB_DIST, html=True))
    with socket.socket() as port_socket:
        port_socket.bind(("127.0.0.1", 0))
        port = port_socket.getsockname()[1]
    # 공통 로컬 접근 검사는 이 테스트 포트에 맞춰 적용한다.
    app.user_middleware.clear()
    from mailmgr.app.security import LocalOnlyMiddleware

    origin = f"http://127.0.0.1:{port}"
    app.add_middleware(
        LocalOnlyMiddleware,
        allowed_hosts=frozenset({f"127.0.0.1:{port}"}),
        allowed_origins=frozenset({origin}),
    )
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="critical", access_log=False)
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    until = time.monotonic() + 10
    while not server.started and thread.is_alive() and time.monotonic() < until:
        time.sleep(0.01)
    assert server.started
    try:
        yield origin
    finally:
        server.should_exit = True
        thread.join(timeout=10)


def test_external_images_require_click_and_script_never_runs(
    browser_server: tuple[str, int], tmp_path: Path
) -> None:
    sync_api = pytest.importorskip("playwright.sync_api")
    origin, mid = browser_server
    with sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="chromium", headless=True)
        page = browser.new_page()
        requests: list[str] = []
        page.request.post(origin + "/api/settings/viewer", data={"block_external_images": True})

        def intercept(route: object) -> None:
            requests.append(route.request.url)
            route.fulfill(status=200, content_type="image/png", body=PIXEL)

        page.route("https://track.test/**", intercept)
        page.goto(f"{origin}/mail/{mid}?chunk=1")
        body = page.frame_locator('iframe[title="메일 본문"]')
        assert body.locator("table td").first.inner_text() == "근거 문장입니다."
        page.wait_for_load_state("networkidle")
        assert requests == []
        assert page.evaluate("window.pwned === undefined")
        assert (
            page.locator('iframe[title="메일 본문"]').get_attribute("sandbox")
            == "allow-same-origin allow-popups allow-popups-to-escape-sandbox"
        )
        assert body.locator("script,form,iframe").count() == 0
        sync_api.expect(body.locator("mark[data-evidence]")).to_have_text("근거 문장입니다.")
        preview = page.get_by_role("button", name=re.compile(r" 미리보기$"))
        preview.nth(0).click()
        sync_api.expect(page.locator(".attachment-preview img")).to_be_visible()
        page.get_by_role("button", name="닫기", exact=True).click()
        preview.nth(1).click()
        sync_api.expect(page.locator('iframe[title="PDF 미리보기"]')).to_be_visible()
        page.wait_for_load_state("networkidle")
        page.wait_for_function("""() => document.querySelector('iframe[title="PDF 미리보기"]')
            ?.contentDocument?.contentType === 'application/pdf'""")
        page.screenshot(path=str(tmp_path / "pdf-preview.png"), full_page=True)
        page.get_by_role("button", name="닫기", exact=True).click()
        page.screenshot(path=str(tmp_path / "viewer.png"), full_page=True)
        with page.expect_request("https://track.test/pixel"):
            page.get_by_role("button", name="표시", exact=True).click()
        page.wait_for_load_state("networkidle")
        page.wait_for_function(
            "document.querySelector('iframe')?.contentDocument?.images[0]?.naturalWidth > 0"
        )
        assert requests == ["https://track.test/pixel"]
        assert page.evaluate("window.pwned === undefined")
        # 선택은 저장하지 않는다. 같은 메일을 새로 열면 다시 차단된다.
        requests.clear()
        page.reload(wait_until="networkidle")
        assert page.get_by_role("button", name="표시", exact=True).is_visible()
        assert requests == []
        browser.close()


def test_default_https_images_load_without_click_and_http_stays_blocked(
    browser_server: tuple[str, int],
) -> None:
    sync_api = pytest.importorskip("playwright.sync_api")
    origin, mid = browser_server
    with sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page()
        requests: list[str] = []

        def intercept(route: object) -> None:
            requests.append(route.request.url)
            route.fulfill(status=200, content_type="image/png", body=PIXEL)

        page.route("**://track.test/**", intercept)
        page.goto(f"{origin}/mail/{mid}", wait_until="networkidle")
        assert requests == ["https://track.test/pixel"]
        assert page.get_by_role("button", name="표시", exact=True).count() == 0
        page.wait_for_function(
            "document.querySelector('iframe')?.contentDocument?.images[0]?.naturalWidth > 0"
        )
        assert page.evaluate("window.pwned === undefined")
        browser.close()


def test_restored_cid_images_render_in_browser_and_parent(env: tuple) -> None:
    from mailmgr.features.ingestion.domain.props import PR_ATTACH_CONTENT_ID
    from mailmgr.features.ingestion.normalize import Normalizer

    store, cap, scan, folder = env
    digest = store.blobs.put(PIXEL)
    image = AttachmentBag(
        {
            PR_ATTACH_CONTENT_ID: u("quoted"),
            PR_ATTACH_LONG_FILENAME: u("quoted.png"),
            PR_ATTACH_MIME_TAG: u("image/png"),
        },
        blob_hash=digest,
        size=len(PIXEL),
    )
    mid = put(
        cap,
        scan,
        folder,
        synthetic(
            '<p>새 본문</p><div id="divRplyFwdMsg">From: old@test<br>'
            "Sent: 2026-01-02 09:00<br>To: me@test<br>"
            'Subject: 인용 이미지</div><p>이전 본문<img src="cid:quoted"></p>',
            attachments=[image],
        ),
    )
    Normalizer(store.writer, store.blobs).normalize(mid)
    restored = store.writer.execute("SELECT id FROM mail WHERE is_restored=1").fetchone()[0]
    sync_api = pytest.importorskip("playwright.sync_api")
    with serve_viewer(store) as origin, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page()
        for mail_id in (restored, mid):
            page.goto(f"{origin}/mail/{mail_id}")
            frame = page.frame_locator('iframe[title="메일 본문"]')
            sync_api.expect(frame.locator("img")).to_have_attribute(
                "src", f"/api/mails/{mail_id}/images/{digest}"
            )
            page.wait_for_function(
                "document.querySelector('iframe')?.contentDocument?.images[0]?.naturalWidth > 0"
            )
            assert "img:" not in frame.locator("body").inner_text()
        page.goto(f"{origin}/mail/{restored}")
        source = page.get_by_role("region", name="인용한 메일")
        sync_api.expect(source).to_contain_text("받은 편지함")
        source.get_by_role("link", name="뷰어 시험").click()
        sync_api.expect(page).to_have_url(f"{origin}/mail/{mid}")
        sync_api.expect(page.get_by_role("region", name="인용한 메일")).to_have_count(0)
        browser.close()


def test_external_image_setting_checkbox_persists(env: tuple) -> None:
    from mailmgr.app.mailbox import mailbox_services
    from mailmgr.app.viewer_api import mailbox_router

    store = env[0]

    def configure(app: FastAPI) -> None:
        app.include_router(mailbox_router(lambda: store, mailbox_services))

        @app.get("/api/setup")
        def setup() -> dict:
            return {"completed": True}

        @app.get("/api/health")
        def health() -> dict:
            return {"status": "ok", "version": "test"}

    sync_api = pytest.importorskip("playwright.sync_api")
    with serve_viewer(store, configure=configure) as origin, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page()
        page.goto(origin + "/#settings")
        checkbox = page.get_by_label("외부 이미지 차단", exact=True)
        sync_api.expect(checkbox).to_be_enabled()
        sync_api.expect(checkbox).not_to_be_checked()
        with page.expect_response(
            lambda response: (
                response.url.endswith("/api/settings/viewer") and response.request.method == "POST"
            )
        ):
            checkbox.check()
        page.reload()
        sync_api.expect(checkbox).to_be_checked()
        with page.expect_response(
            lambda response: (
                response.url.endswith("/api/settings/viewer") and response.request.method == "POST"
            )
        ):
            checkbox.uncheck()
        page.reload()
        sync_api.expect(checkbox).not_to_be_checked()
        browser.close()


def test_sample_twenty_mails_in_browser(sample_store: Store, tmp_path: Path) -> None:
    sync_api = pytest.importorskip("playwright.sync_api")
    save_viewer_settings(default_config_store(), True)
    rows = sample_store.writer.execute(
        "SELECT m.id,b.body_source FROM mail m JOIN mail_body b ON b.mail_id=m.id"
        " WHERE m.is_restored=0 ORDER BY m.id"
    ).fetchall()
    # 선택 순서를 섞어 RTF 전용 샘플도 반드시 포함한다.
    selected = list(
        dict.fromkeys(
            [
                r["id"]
                for source in ("rtf_pure", "rtf_html", "plain", "html")
                for r in [item for item in rows if item["body_source"] == source][:5]
            ]
            + [r["id"] for r in rows]
        )
    )[:20]
    assert len(selected) == 20
    with serve_viewer(sample_store) as origin, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page()
        external = []

        def network(route: object) -> None:
            if route.request.url.startswith(origin + "/"):
                route.continue_()
            else:
                external.append(route.request.url)
                route.abort()

        page.route("**/*", network)
        for mid in selected:
            page.goto(f"{origin}/mail/{mid}")
            frame = page.frame_locator('iframe[title="메일 본문"]')
            sync_api.expect(frame.locator("body")).not_to_be_empty()
            page.wait_for_function("""() => {
                const doc = document.querySelector('iframe')?.contentDocument;
                return doc && doc.readyState === 'complete' && [...doc.images].every(img =>
                    !img.getAttribute('src')?.startsWith('/api/') || (img.complete && img.naturalWidth > 0));
            }""")
            assert not page.locator('[role="alert"]').count()
            # 본문 전체가 iframe 안 스크롤 없이 보인다(높이를 본문에 맞춤).
            page.wait_for_function("""() => {
                const frame = document.querySelector('iframe');
                return frame.clientHeight + 4 >= frame.contentDocument.documentElement.scrollHeight;
            }""")
        assert external == []
        page.screenshot(path=str(tmp_path / "sample-viewer.png"), full_page=True)
        browser.close()
