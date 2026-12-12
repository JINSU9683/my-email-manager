"""옵트인 실제 브라우저 시험. 외부 이미지 요청은 전부 가로채고 원격 통신하지 않는다."""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import unquote, urlencode

import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.responses import FileResponse, HTMLResponse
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


@pytest.fixture(scope="module")
def viewer_harness(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """실제 뷰어를 속성으로 여는 작은 브라우저 진입점만 임시로 빌드한다."""
    output = tmp_path_factory.mktemp("viewer-harness")
    web = WEB_DIST.parent
    node = shutil.which("node")
    assert node, "브라우저 시험용 뷰어 빌드에 Node.js가 필요합니다"
    entry = (
        "import React from 'react'; import {createRoot} from 'react-dom/client';"
        f"import {{ViewerContent}} from {json.dumps((web / 'src/viewer.tsx').as_posix())};"
        f"import {json.dumps((web / 'src/index.css').as_posix())};"
        "const root = createRoot(document.getElementById('root'));"
        "window.renderViewer = props => root.render(React.createElement(ViewerContent, props));"
    )
    script = (
        "import {build} from 'vite';"
        "await build({configFile:false, define:{'process.env.NODE_ENV':'\"production\"'},"
        "plugins:[{name:'viewer-harness',"
        "resolveId(id){if(id==='viewer-harness') return id},"
        f"load(id){{if(id==='viewer-harness') return {json.dumps(entry)}}}}}],"
        f"build:{{outDir:{json.dumps(output.as_posix())},"
        "rollupOptions:{input:'viewer-harness',output:{entryFileNames:'viewer-harness.js',"
        "assetFileNames:'viewer-harness[extname]'}}}});"
    )
    result = subprocess.run(
        [node, "--input-type=module", "-"],
        input=script,
        encoding="utf-8",
        cwd=web,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return output


@pytest.fixture
def find_server(env: tuple, viewer_harness: Path) -> Iterator[tuple[str, int]]:
    store, cap, scan, folder = env
    files = [
        AttachmentBag(
            {PR_ATTACH_LONG_FILENAME: u(name), PR_ATTACH_MIME_TAG: u(mime)},
            blob_hash=store.blobs.put(content),
            size=len(content),
        )
        for name, mime, content in (
            ("evidence.txt", "text/plain", b"synthetic file"),
            ("evidence.png", "image/png", PIXEL),
        )
    ]
    mid = put(
        cap,
        scan,
        folder,
        synthetic(
            '<p>메일 시작</p><p style="margin-top:1800px">근거 <b>문장</b>입니다.</p>'
            "<table><tr><td>표의 첫째\n 칸</td><td>둘째 칸입니다.</td></tr></table>"
            '<p>대체 위치입니다.</p><p style="margin-bottom:1200px">마지막</p>',
            attachments=files,
        ),
    )
    documents = store.data_dir / "okf/mails/2026-03"
    documents.mkdir(parents=True)
    for ordinal in (1, 2):
        (documents / f"m-{mid:06d}.a{ordinal}.md").write_text("파일 근거 문장입니다.", encoding="utf-8")

    def configure(app: FastAPI) -> None:
        app.mount("/viewer-harness", StaticFiles(directory=viewer_harness))

        @app.get("/viewer-props")
        def props_page() -> HTMLResponse:
            return HTMLResponse(
                '<div id="root"></div><link rel="stylesheet" href="/viewer-harness/viewer-harness.css">'
                '<script type="module" src="/viewer-harness/viewer-harness.js"></script>'
            )

    with serve_viewer(
        store,
        evidence={
            "text": "대체 위치입니다.",
            "part": "mail_body",
            "attachment_id": None,
            "blob_hash": None,
        },
        configure=configure,
    ) as origin:
        yield origin, mid


@pytest.fixture
def find_page() -> Iterator:
    sync_api = pytest.importorskip("playwright.sync_api")
    with sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1280, "height": 720})
        yield page
        browser.close()


def evidence_text(page: object) -> str:
    return (
        page.frame_locator('iframe[title="메일 본문"]')
        .locator("mark[data-evidence]")
        .evaluate_all("marks => marks.map(mark => mark.textContent).join('')")
    )


def test_find_fragment_highlights_and_scrolls(find_server: tuple[str, int], find_page: object) -> None:
    origin, mid = find_server
    page = find_page
    page.goto(f"{origin}/mail/{mid}#" + urlencode({"find": "근거 문장입니다."}))
    page.wait_for_function("""() => {
        const frame = document.querySelector('iframe[title="메일 본문"]');
        const mark = frame?.contentDocument?.querySelector('mark[data-evidence]');
        if (!mark) return false;
        const top = frame.getBoundingClientRect().top + mark.getBoundingClientRect().top;
        return top >= 0 && top < innerHeight;
    }""")
    assert re.sub(r"\s", "", evidence_text(page)) == "근거문장입니다."
    assert page.evaluate("scrollY") > 1000
    # 같은 메일에서 다른 출처를 골라도 이전 강조는 남지 않는다.
    page.evaluate("location.hash = 'find=' + encodeURIComponent('대체 위치입니다.')")
    page.wait_for_function("""() => document.querySelector('iframe[title="메일 본문"]')
        ?.contentDocument?.querySelector('mark[data-evidence]')?.textContent === '대체 위치입니다.'""")
    assert evidence_text(page) == "대체 위치입니다."
    page.evaluate("location.hash = ''")
    page.wait_for_function("""() => !document.querySelector('iframe[title="메일 본문"]')
        ?.contentDocument?.querySelector('mark[data-evidence]')""")


def test_find_ignores_whitespace_and_spans_table_cells(
    find_server: tuple[str, int], find_page: object
) -> None:
    origin, mid = find_server
    page = find_page
    page.goto(f"{origin}/mail/{mid}#" + urlencode({"find": "표의첫째칸 둘째\n칸입니다."}))
    marks = page.frame_locator('iframe[title="메일 본문"]').locator("td mark[data-evidence]")
    pytest.importorskip("playwright.sync_api").expect(marks).to_have_count(2)
    assert re.sub(r"\s", "", evidence_text(page)) == "표의첫째칸둘째칸입니다."


def test_find_uses_fallback_when_sentence_missing(find_server: tuple[str, int], find_page: object) -> None:
    origin, mid = find_server
    page = find_page
    page.goto(
        f"{origin}/mail/{mid}#" + urlencode({"find": "원본에는 없는 문장", "fallback": "대체 위치입니다."})
    )
    marks = page.frame_locator('iframe[title="메일 본문"]').locator("mark[data-evidence]")
    pytest.importorskip("playwright.sync_api").expect(marks).to_have_text("대체 위치입니다.")


def test_find_short_sentence_takes_priority_over_fallback(
    find_server: tuple[str, int], find_page: object
) -> None:
    origin, mid = find_server
    page = find_page
    page.goto(f"{origin}/mail/{mid}#" + urlencode({"find": "문장", "fallback": "대체 위치입니다."}))
    marks = page.frame_locator('iframe[title="메일 본문"]').locator("mark[data-evidence]")
    pytest.importorskip("playwright.sync_api").expect(marks).to_have_text("문장")


@pytest.mark.parametrize("filename", ["evidence.txt", "evidence.png"])
def test_find_file_evidence_highlights_chip_and_opens_text(
    find_server: tuple[str, int], find_page: object, filename: str
) -> None:
    origin, mid = find_server
    page = find_page
    files = page.request.get(f"{origin}/api/mails/{mid}").json()["attachments"]
    file = next(item for item in files if item["filename"] == filename)
    page.goto(
        f"{origin}/mail/{mid}#" + urlencode({"find": "파일 근거 문장입니다.", "file": file["blob_hash"]})
    )
    sync_api = pytest.importorskip("playwright.sync_api")
    chip = page.locator(f'.evidence-file[data-attachment="{file["id"]}"]')
    sync_api.expect(chip).to_be_visible()
    text = page.frame_locator('iframe[title="첨부 추출 텍스트"]')
    sync_api.expect(text.locator("body")).to_contain_text("파일 근거 문장입니다.")
    assert evidence_text(page) == ""
    page.get_by_role("button", name="닫기", exact=True).click()
    sync_api.expect(page.locator('iframe[title="첨부 추출 텍스트"]')).to_have_count(0)


def test_no_highlight_when_nothing_matches(find_server: tuple[str, int], find_page: object) -> None:
    origin, mid = find_server
    page = find_page
    page.goto(
        f"{origin}/mail/{mid}#" + urlencode({"find": "없는 근거입니다.", "fallback": "없는 대체 글입니다."}),
        wait_until="networkidle",
    )
    assert evidence_text(page) == ""
    assert page.locator("[role=alert]").count() == 0


def test_chunk_query_still_works(find_server: tuple[str, int], find_page: object) -> None:
    origin, mid = find_server
    page = find_page
    page.goto(f"{origin}/mail/{mid}?chunk=1")
    marks = page.frame_locator('iframe[title="메일 본문"]').locator("mark[data-evidence]")
    pytest.importorskip("playwright.sync_api").expect(marks).to_have_text("대체 위치입니다.")


def test_fragment_text_not_in_server_requests(find_server: tuple[str, int], find_page: object) -> None:
    origin, mid = find_server
    page = find_page
    requests = []
    page.on("request", lambda request: requests.append(unquote(request.url)))
    page.goto(
        f"{origin}/mail/{mid}#" + urlencode({"find": "근거 문장입니다.", "fallback": "대체 위치입니다."}),
        wait_until="networkidle",
    )
    assert requests
    assert all("find=" not in url and "fallback=" not in url for url in requests)
    assert all("근거" not in url and "대체" not in url for url in requests)


def test_embedded_highlight_updates_and_standalone_link_preserves_evidence(
    find_server: tuple[str, int], find_page: object
) -> None:
    origin, mid = find_server
    page = find_page
    # 메일함의 주소 조각은 속성으로 받은 강조와 섞지 않는다.
    page.goto(origin + "/viewer-props#find=없는문장")
    page.wait_for_function("typeof window.renderViewer === 'function'")
    props = {"mailId": mid, "embedded": True, "highlight": {"text": "근거 문장입니다."}}
    page.evaluate("props => renderViewer(props)", props)
    marks = page.frame_locator('iframe[title="메일 본문"]').locator("mark[data-evidence]")
    pytest.importorskip("playwright.sync_api").expect(marks).to_have_count(3)
    assert re.sub(r"\s", "", evidence_text(page)) == "근거문장입니다."
    props["highlight"] = {"text": "없는 문장", "fallback": "대체 위치입니다."}
    page.evaluate("props => renderViewer(props)", props)
    pytest.importorskip("playwright.sync_api").expect(marks).to_have_text("대체 위치입니다.")
    with page.expect_popup() as opened:
        page.get_by_role("link", name="따로 열기").click()
    popup = opened.value
    fallback = popup.frame_locator('iframe[title="메일 본문"]').locator("mark[data-evidence]")
    pytest.importorskip("playwright.sync_api").expect(fallback).to_have_text("대체 위치입니다.")
    popup.close()
    # 사용자가 다른 파일을 미리 보는 중에 출처를 바꿔도 새 근거 파일이 열린다.
    page.get_by_role("button", name="evidence.png 미리보기").click()
    pytest.importorskip("playwright.sync_api").expect(page.locator(".attachment-preview img")).to_be_visible()
    files = page.request.get(f"{origin}/api/mails/{mid}").json()["attachments"]
    file = next(item for item in files if item["filename"] == "evidence.txt")
    props["highlight"] = {"text": "파일 근거", "attachmentId": file["id"], "blobHash": None}
    page.evaluate("props => renderViewer(props)", props)
    text = page.frame_locator('iframe[title="첨부 추출 텍스트"]')
    pytest.importorskip("playwright.sync_api").expect(text.locator("body")).to_contain_text(
        "파일 근거 문장입니다."
    )
    assert page.locator(".evidence-file").get_attribute("data-attachment") == str(file["id"])
    assert evidence_text(page) == ""
    assert "file=" + file["blob_hash"] in page.get_by_role("link", name="따로 열기").get_attribute("href")
    del props["highlight"]
    page.evaluate("props => renderViewer(props)", props)
    pytest.importorskip("playwright.sync_api").expect(page.locator(".evidence-file")).to_have_count(0)
    pytest.importorskip("playwright.sync_api").expect(
        page.locator('iframe[title="첨부 추출 텍스트"]')
    ).to_have_count(0)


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
