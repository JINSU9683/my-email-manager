from __future__ import annotations

import hashlib
import json
import shutil
import struct
from collections.abc import Iterator
from datetime import date
from email.message import EmailMessage
from pathlib import Path

import compressed_rtf
import pytest
from bs4 import BeautifulSoup
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mailmgr.app.assembly import MIGRATIONS, viewer_services
from mailmgr.app.security import LocalOnlyMiddleware
from mailmgr.app.viewer_api import make_router, viewer_settings_router
from mailmgr.core.config.start_date import save_start_date
from mailmgr.core.jobs import JobRunner, JobState
from mailmgr.core.ports import MailBody, MailImage
from mailmgr.core.store import Store
from mailmgr.features.ingestion.body import extract_body
from mailmgr.features.ingestion.capture import Captured, Capturer, Scan, copy_ref_from_bag
from mailmgr.features.ingestion.domain.props import (
    PR_ATTACH_CONTENT_ID,
    PR_ATTACH_LONG_FILENAME,
    PR_ATTACH_METHOD,
    PR_ATTACH_MIME_TAG,
    PR_BODY,
    PR_HTML,
    PR_INTERNET_CPID,
    PR_RTF_COMPRESSED,
    PT_BINARY,
    PT_LONG,
    PT_STRING8,
    AttachmentBag,
    Prop,
)
from mailmgr.features.ingestion.normalize import Normalizer
from mailmgr.features.ingestion.pst_job import PST_CAPTURE, PstCaptureJob, register_pst
from mailmgr.features.ingestion.read import MailReader
from mailmgr.features.viewer.render import render_body
from mailmgr.features.viewer.service import Viewer

from ..ingestion.conftest import SAMPLE_PST
from ..ingestion.synth import embedded_attachment, mail, put, u

PNG = b"\x89PNG\r\n\x1a\n" + b"synthetic-image"


@pytest.fixture
def env(tmp_path: Path) -> Iterator[tuple[Store, Capturer, Scan, int]]:
    store = Store(tmp_path)
    store.migrate(MIGRATIONS)
    store.writer.execute("INSERT INTO source(kind,display_name) VALUES ('pst','시험 사본')")
    cap = Capturer(store.writer, store.blobs)
    yield store, cap, Scan(1, 1, False), cap.folder_id(1, "inbox", "받은 편지함")
    store.close()


def synthetic(html: str = "<p>본문</p>", **kwargs: object):
    return mail(
        "viewer",
        subject="뷰어 시험",
        sender=("보낸 사람", "a@example.test"),
        to=[("받는 사람", "b@example.test")],
        minutes=0,
        html=html,
        **kwargs,
    )


def viewer_app(store: Store, evidence: dict | None = None) -> FastAPI:
    app = FastAPI()

    def factory(source: Store):
        viewer, lookup, close = viewer_services(source)
        return viewer, (lambda mid, cid: evidence) if evidence else lookup, close

    app.include_router(make_router(lambda: store, factory))
    app.include_router(viewer_settings_router(lambda: store))
    app.add_middleware(
        LocalOnlyMiddleware,
        allowed_hosts=frozenset({"testserver", "127.0.0.1:8765"}),
        allowed_origins=frozenset({"http://127.0.0.1:8765"}),
    )
    return app


@pytest.mark.parametrize("charset", ["ks_c_5601-1987", "euc-kr", "utf-8"])
def test_charset_html_and_source_order(charset: str) -> None:
    bag = synthetic()
    codec = "utf-8" if charset == "utf-8" else "cp949"
    text = f'<meta charset="{charset}"><p>한글 똠방각하</p>'
    bag.props[PR_HTML] = Prop(PT_BINARY, text.encode(codec))
    bag.props.pop(PR_INTERNET_CPID)
    bag.props[PR_BODY] = u("텍스트 대체")
    got = extract_body(bag)
    assert got.source == "html" and "똠방각하" in (got.html or "")
    bag.props.pop(PR_HTML)
    assert extract_body(bag).source == "plain"


def test_plain_charset_and_newlines() -> None:
    bag = synthetic()
    bag.props.pop(PR_HTML)
    bag.props[PR_INTERNET_CPID] = Prop(PT_LONG, struct.pack("<i", 51949))
    bag.props[PR_BODY] = Prop(PT_STRING8, "한글 똠방각하\n다음 줄 https://example.test/".encode("cp949"))
    body = extract_body(bag)
    got = render_body(MailBody(body.source, body.text or ""), 1)
    assert "똠방각하\n다음 줄" in got.html
    assert "white-space:pre-wrap" in got.html and "<pre" not in got.html
    assert 'target="_blank"' in got.html and 'rel="noopener noreferrer"' in got.html


def test_sanitize_preserves_format_and_blocks_active_content() -> None:
    dirty = """<style>td {color: red; background:url(https://track.test/css)} @import "https://track.test/a";</style>
    <table style="font-family:Arial;background:url('//track.test/b')">
      <tr><td colspan="2"><b>표</b></td></tr></table>
    <script>parent.pwned=1</script><iframe src="https://track.test/frame"></iframe>
    <form action="/api/test">양식</form><img src="https://track.test/pixel" onerror="alert(1)">
    <a href="javascript:alert(1)" onclick="alert(2)">위험</a>
    <a href="mailto:test@example.test">메일</a><object data="evil"></object><meta http-equiv="refresh" content="0;url=https://track.test">"""
    got = render_body(MailBody("html", dirty), 1)
    soup = BeautifulSoup(got.html, "lxml")
    assert not soup.find(["script", "iframe", "form", "object"])
    assert not soup.select("[onclick],[onerror]") and "javascript:" not in got.html
    assert soup.find("table") and soup.find("b").text == "표" and 'colspan="2"' in got.html
    assert "<style>" in got.html and "color: red" in got.html
    assert "url(" not in got.html and "@import" not in got.html
    assert "mailto:test@example.test" in got.html and got.external_images == 1


def test_cid_location_and_remote_css_variants() -> None:
    digest = hashlib.sha256(PNG).hexdigest()
    raw = """<style>p{background:u\\72l(https://track.test)}</style>
      <img src="cid:IMAGE@local"><img src="images/a.png"><img src="//track.test/px">
      <img src="/api/setup"><img src="file:///secret"><img src="cid:missing">"""
    got = render_body(MailBody("html", raw, images=(MailImage(digest, "<image@local>", "images/a.png"),)), 9)
    assert got.html.count(f"/api/mails/9/images/{digest}") == 2
    assert "track.test/px" in got.html and got.external_images == 1
    assert "u\\72l" not in got.html and "file:///" not in got.html and "/api/setup" not in got.html


def test_body_wide_styles_and_malformed_image_url() -> None:
    got = render_body(
        MailBody(
            "html",
            '<body style="font-family:Arial;color:red" id="original">'
            '<p>본문</p><img src="https://[broken"></body>',
        ),
        1,
    )
    soup = BeautifulSoup(got.html, "lxml")
    assert "font-family:Arial;color:red" in str(soup.find(id="original"))
    assert "https://[broken" not in got.html


def test_local_background_image_is_preserved_and_external_css_removed() -> None:
    digest = hashlib.sha256(PNG).hexdigest()
    body = MailBody(
        "html",
        "<style>p{background:url(cid:inside)}</style>"
        '<p style="background:url(https://track.test/a)">내용</p>',
        images=(MailImage(digest, "inside"),),
    )
    rendered = render_body(body, 1)
    assert f"/api/mails/1/images/{digest}" in rendered.html
    assert "track.test" not in rendered.html


def test_plain_missing_charset_can_fall_back_to_utf8() -> None:
    bag = synthetic()
    bag.props.pop(PR_HTML)
    bag.props.pop(PR_INTERNET_CPID)
    bag.props[PR_BODY] = Prop(PT_STRING8, "주간 보고".encode())
    assert extract_body(bag).text == "주간 보고"


@pytest.mark.parametrize("tag", [PR_HTML, PR_BODY])
def test_body_without_codepage_prefers_cp949_over_utf8(tag: int) -> None:
    bag = synthetic()
    bag.props.pop(PR_HTML)
    bag.props.pop(PR_INTERNET_CPID)
    bag.props[tag] = Prop(PT_BINARY if tag == PR_HTML else PT_STRING8, b"\xc2\xa5")
    body = extract_body(bag)
    assert (body.html if tag == PR_HTML else body.text) == "짜"


@pytest.mark.parametrize("tag", [PR_HTML, PR_BODY])
def test_unicode_body_uses_utf16_despite_western_codepage(tag: int) -> None:
    text = "첨부 본문 및 café"
    bag = synthetic()
    bag.props.pop(PR_HTML)
    bag.props[PR_INTERNET_CPID] = Prop(PT_LONG, (1252).to_bytes(4, "little"))
    bag.props[tag] = u(text)
    body = extract_body(bag)
    assert (body.html if tag == PR_HTML else body.text) == text


def test_pure_rtf_viewer_shows_recovered_korean_and_preserves_western_text() -> None:
    rtf = rb"{\rtf1\ansi\ansicpg1252 \u54620\'e9 \b\'41\'c7\'d1\'b1\'db\b0  caf\'e9}"
    bag = synthetic()
    del bag.props[PR_HTML]
    bag.props[PR_RTF_COMPRESSED] = Prop(PT_BINARY, compressed_rtf.compress(rtf))
    body = extract_body(bag)
    assert body.text == "한 A한글 café"
    html = render_body(MailBody(body.source, body.rtf or "", body.charset), 1).html
    assert "한 A한글 café" in BeautifulSoup(html, "lxml").get_text()


def test_rtf_table_format_picture_charset() -> None:
    korean = "한글 똠".encode("cp949")
    encoded = "".join(f"\\'{byte:02x}" for byte in korean)
    rtf = (
        r"{\rtf1\ansi\ansicpg949{\colortbl;\red255\green0\blue0;}"
        + r"\b 굵게\b0 \i 기울임\i0 \ul 밑줄\ulnone\cf1 빨강\cf0\par "
        + encoded
        + r"\par\trowd\cellx1000\cellx2000\intbl 첫칸\cell 둘째칸\cell\row "
        + r"앞{\pict\pngblip "
        + PNG.hex()
        + r"}뒤}"
    )
    bag = synthetic()
    bag.props.pop(PR_HTML)
    # RTF 원본은 latin-1 바이트와 Unicode 제어어를 쓴다.
    rtf = "".join(f"\\u{ord(c)}?" if ord(c) > 255 else c for c in rtf)
    bag.props[PR_RTF_COMPRESSED] = Prop(PT_BINARY, compressed_rtf.compress(rtf.encode("ascii")))
    body = extract_body(bag)
    assert body.source == "rtf_pure" and body.picts == [PNG]
    digest = hashlib.sha256(PNG).hexdigest()
    got = render_body(
        MailBody(body.source, body.rtf or "", body.charset, (MailImage(digest, pict_index=0),)), 2
    )
    plain = BeautifulSoup(got.html, "lxml").get_text()
    assert "한글 똠" in plain and "굵게" in plain
    assert "font-weight:bold" in got.html and "font-style:italic" in got.html
    assert "text-decoration:underline" in got.html and "#ff0000" in got.html
    assert "<table" in got.html and "<td>첫칸" in got.html and "<td>둘째칸" in got.html
    assert got.html.index("앞") < got.html.index(f"/images/{digest}") < got.html.index("뒤")


def test_rtf_picture_is_available_in_metadata(env: tuple[Store, Capturer, Scan, int]) -> None:
    store, cap, scan, folder = env
    bag = synthetic()
    bag.props.pop(PR_HTML)
    rtf = r"{\rtf1\ansi before{\pict\pngblip " + PNG.hex() + r"}after}"
    bag.props[PR_RTF_COMPRESSED] = Prop(PT_BINARY, compressed_rtf.compress(rtf.encode()))
    mid = put(cap, scan, folder, bag)
    reader = MailReader(store.writer, store.blobs)
    viewer = Viewer(reader, store.data_dir / "okf", lambda _: None)
    value = reader.read(mid)
    assert value
    meta = viewer.metadata(value)
    assert meta["attachments"][0]["filename"] == "본문 그림 1"
    client = TestClient(viewer_app(store))
    assert client.get(f"/api/mails/{mid}").status_code == 200


def test_api_body_files_permissions_and_restored(env: tuple[Store, Capturer, Scan, int]) -> None:
    store, cap, scan, folder = env
    image = AttachmentBag(
        {
            PR_ATTACH_METHOD: Prop(PT_LONG, struct.pack("<i", 1)),
            PR_ATTACH_CONTENT_ID: u("image"),
            PR_ATTACH_LONG_FILENAME: u("사진.png"),
            PR_ATTACH_MIME_TAG: u("image/png"),
        }
    )
    pdf = AttachmentBag(
        {
            PR_ATTACH_METHOD: Prop(PT_LONG, struct.pack("<i", 1)),
            PR_ATTACH_LONG_FILENAME: u("a.pdf"),
            PR_ATTACH_MIME_TAG: u("application/pdf"),
        }
    )
    unsafe = AttachmentBag(
        {
            PR_ATTACH_METHOD: Prop(PT_LONG, struct.pack("<i", 1)),
            PR_ATTACH_LONG_FILENAME: u("a.html"),
            PR_ATTACH_MIME_TAG: u("text/html"),
        }
    )
    bag = synthetic(
        '<p>원본 본문</p><img src="cid:image"><img src="https://track.test/pixel">',
        attachments=[image, pdf, unsafe],
    )
    data = {0: PNG, 1: b"%PDF-1.7\n", 2: b"<script>alert(1)</script>"}
    mid = cap.capture(scan, folder, copy_ref_from_bag(bag, "api"), lambda: Captured("pst_props", bag, data))[
        1
    ]
    assert mid
    Normalizer(store.writer, store.blobs).normalize(mid)
    # 실제 요청은 읽기 연결만 쓴다. 테스트 클라이언트가 쓰기 연결을 만들 필요도 없게 둔다.
    client = TestClient(viewer_app(store))
    response = client.get(f"/api/mails/{mid}")
    assert response.status_code == 200
    metadata = response.json()
    assert metadata["subject"] == "뷰어 시험" and metadata["external_images"] == 1
    assert "body" not in metadata and len(metadata["recipients"]) == 1
    assert metadata["thread"][0]["has_attachments"] is True
    assert metadata["thread"][0]["restored"] is False
    body = client.get(metadata["body_url"] + "?external=0")
    assert body.headers["x-content-type-options"] == "nosniff"
    assert "img-src 'self' data:;" in body.headers["content-security-policy"]
    assert " https:" not in body.headers["content-security-policy"]
    assert (
        "img-src 'self' data: https:;"
        in client.get(metadata["body_url"] + "?external=1").headers["content-security-policy"]
    )
    for file, disposition in zip(metadata["attachments"], ("inline", "inline", "attachment"), strict=True):
        result = client.get(file["url"])
        assert result.status_code == 200 and result.headers["content-disposition"].startswith(disposition)
        assert result.headers["x-content-type-options"] == "nosniff"
    digest = hashlib.sha256(PNG).hexdigest()
    assert client.get(f"/api/mails/{mid}/images/{digest}").content == PNG
    assert client.get(f"/api/mails/999/images/{digest}").status_code == 404
    assert client.get(f"/api/mails/{mid}", headers={"Host": "evil.test"}).status_code == 400
    assert client.get(f"/api/mails/{mid}", headers={"Origin": "https://evil.test"}).status_code == 403
    store.writer.execute("INSERT INTO mail(subject,is_restored,created_at) VALUES ('복원',1,'2026-03-01')")
    restored = store.writer.execute("SELECT max(id) FROM mail").fetchone()[0]
    store.writer.execute(
        "INSERT INTO mail_body(mail_id,body_source,new_body_md,normalizer_version)"
        " VALUES (?,'quote','**새 본문**',2)",
        (restored,),
    )
    restored_meta = client.get(f"/api/mails/{restored}").json()
    assert restored_meta["restored"]
    assert "<strong>새 본문</strong>" in client.get(restored_meta["body_url"]).text


def test_viewer_marks_mails_before_start_date(env: tuple[Store, Capturer, Scan, int]) -> None:
    """가져오기 시작일: 뷰어는 기간 밖 메일도 열되 그 메일과 같은 스레드 목록에 "기간 밖"을 표시한다."""
    store, cap, scan, folder = env
    bag = synthetic()  # 받은 시각 2026-03-02
    mid = cap.capture(scan, folder, copy_ref_from_bag(bag, "old"), lambda: Captured("pst_props", bag, {}))[1]
    assert mid
    Normalizer(store.writer, store.blobs).normalize(mid)
    client = TestClient(viewer_app(store))
    assert client.get(f"/api/mails/{mid}").json()["outside"] is False
    save_start_date(store.config, date(2026, 4, 1))
    metadata = client.get(f"/api/mails/{mid}").json()
    assert metadata["outside"] is True
    assert [item["outside"] for item in metadata["thread"]] == [True]


def test_embedded_mail_opens_in_same_viewer(env: tuple[Store, Capturer, Scan, int]) -> None:
    store, cap, scan, folder = env
    inner = synthetic("<b>첨부 메일 본문</b>")
    inner.props.pop(0x300B)  # 독립된 원본과 중복 키가 없어도 내부 메일 ID로 연다.
    outer = synthetic(attachments=[embedded_attachment(inner)])
    mid = put(cap, scan, folder, outer)
    reader = MailReader(store.writer, store.blobs)
    value = reader.read(mid)
    assert value and value.attachments[0].embedded_mail_id
    attached = reader.attached(mid, value.attachments[0].id)
    assert attached and "첨부 메일 본문" in attached.body.content
    assert reader.attached(999, value.attachments[0].id) is None


@pytest.mark.parametrize(("declared", "actual"), [("utf-8", "utf-8"), ("windows-1252", "cp949")])
def test_eml_body_inline_images_and_files(
    env: tuple[Store, Capturer, Scan, int], declared: str, actual: str
) -> None:
    store, cap, scan, folder = env
    eml = EmailMessage()
    eml["From"], eml["To"], eml["Subject"] = (
        "Sender <s@example.test>",
        "Receiver <r@example.test>",
        "첨부 EML",
    )
    eml.set_content("대체 본문")
    html = '<p>첨부 본문</p><img src="cid:inside">'
    eml.add_alternative(html.encode(actual), maintype="text", subtype="html")
    eml.get_payload()[1].set_param("charset", declared)
    eml.get_payload()[1].add_related(
        PNG, maintype="image", subtype="png", cid="<inside>", filename="inside.png"
    )
    eml.add_attachment(b"%PDF-1.7\n", maintype="application", subtype="pdf", filename="inside.pdf")
    blob = store.blobs.put(eml.as_bytes())
    att = AttachmentBag(
        {PR_ATTACH_LONG_FILENAME: u("attached.eml"), PR_ATTACH_MIME_TAG: u("message/rfc822")},
        blob_hash=blob,
        size=len(eml.as_bytes()),
    )
    mid = put(cap, scan, folder, synthetic(attachments=[att]))
    client = TestClient(viewer_app(store))
    attachment = client.get(f"/api/mails/{mid}").json()["attachments"][0]
    base = attachment["url"] + "/mail"
    opened = client.get(base).json()
    assert opened["subject"] == "첨부 EML" and opened["sender_address"] == "s@example.test"
    body = client.get(opened["body_url"])
    assert "첨부 본문" in body.text
    digest = hashlib.sha256(PNG).hexdigest()
    assert f"{base}/images/{digest}" in body.text
    assert client.get(f"{base}/images/{digest}").content == PNG
    pdf = next(a for a in opened["attachments"] if a["filename"] == "inside.pdf")
    assert client.get(pdf["url"]).headers["content-disposition"].startswith("inline")
    assert client.get(f"/api/mails/999/attachments/{attachment['id']}/mail").status_code == 404


def test_document_links_and_summary_are_separate_from_body(env: tuple[Store, Capturer, Scan, int]) -> None:
    store, cap, scan, folder = env
    image = AttachmentBag(
        {PR_ATTACH_CONTENT_ID: u("cid"), PR_ATTACH_LONG_FILENAME: u("inline.png")},
        blob_hash=store.blobs.put(PNG),
        size=len(PNG),
    )
    doc = AttachmentBag({PR_ATTACH_LONG_FILENAME: u("a.txt")}, blob_hash=store.blobs.put(b"file"), size=4)
    mid = put(cap, scan, folder, synthetic('<p>원본</p><img src="cid:cid">', attachments=[image, doc]))
    okf = store.data_dir / "okf"
    (okf / "mails/2026-03").mkdir(parents=True)
    (okf / "ai/mails/2026-03").mkdir(parents=True)
    (okf / f"mails/2026-03/m-{mid:06d}.a1.md").write_text("첨부 추출 내용", encoding="utf-8")
    (okf / f"ai/mails/2026-03/m-{mid:06d}.md").write_text("메일 해석 내용", encoding="utf-8")
    store.writer.execute(
        "INSERT INTO mail_interpretation(mail_id,status,summary,summary_method,input_hash)"
        " VALUES (?,'done','AI 요약 내용','body','test')",
        (mid,),
    )
    client = TestClient(viewer_app(store))
    meta = client.get(f"/api/mails/{mid}").json()
    assert meta["summary"] == "AI 요약 내용"
    visible = [a for a in meta["attachments"] if not a["inline"]]
    assert len(visible) == 1
    assert client.get(visible[0]["text_url"]).text == "첨부 추출 내용"
    assert client.get(meta["interpretation_url"]).text == "메일 해석 내용"
    assert "AI 요약 내용" not in client.get(meta["body_url"]).text


def test_evidence_api_checks_mail_ownership_and_stale_chunks(
    env: tuple[Store, Capturer, Scan, int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mailmgr.app import assembly

    store, cap, scan, folder = env
    mid = put(cap, scan, folder, synthetic("<p>근거 본문</p>"))
    conn = store.writer
    for cid, owner in ((1, str(mid)), (2, "999")):
        conn.execute(
            "INSERT INTO index_source(owner_kind,owner_key,input_hash,triage_state,embed_model,indexed_at)"
            " VALUES ('mail',?,'test','indexed','fake','2026-11-09')",
            (owner,),
        )
        conn.execute(
            "INSERT INTO index_chunk(id,owner_kind,owner_key,seq,part,start,end,token_count,embed_model)"
            " VALUES (?,'mail',?,0,'mail_body',0,5,2,'fake')",
            (cid, owner),
        )
    monkeypatch.setattr(assembly, "chunk_text", lambda *_: "근거 본문")
    client = TestClient(viewer_app(store))
    found = client.get(f"/api/mails/{mid}/evidence?chunk=1")
    assert found.status_code == 200 and found.json()["text"] == "근거 본문"
    assert client.get(f"/api/mails/{mid}/evidence?chunk=2").status_code == 404

    def stale(*_: object) -> str:
        raise ValueError("다시 색인이 필요함")

    monkeypatch.setattr(assembly, "chunk_text", stale)
    assert client.get(f"/api/mails/{mid}/evidence?chunk=1").status_code == 409


def test_direct_viewer_url_serves_built_spa(tmp_path: Path) -> None:
    from mailmgr.app.config import Settings
    from mailmgr.app.server import create_app

    dist = tmp_path / "web"
    dist.mkdir()
    (dist / "index.html").write_text("<html>앱 화면</html>", encoding="utf-8")
    client = TestClient(
        create_app(Settings(port=8765, data_dir=tmp_path / "data", web_dist=dist)),
        base_url="http://127.0.0.1:8765",
    )
    assert "앱 화면" in client.get("/mail/12?chunk=1").text
    assert "앱 화면" in client.get("/mail/12/attachment/3").text
    assert client.get("/api/mails/no-such-id").status_code == 422


@pytest.mark.slow
def test_sample_copy_all_original_mails_render(tmp_path: Path) -> None:
    if not SAMPLE_PST.is_file():
        pytest.skip("샘플 배포본 없음")
    pst = tmp_path / "sample-copy.pst"
    shutil.copyfile(SAMPLE_PST, pst)
    store = Store(tmp_path / "sample-data")
    try:
        store.migrate(MIGRATIONS)
        source = register_pst(store.writer, pst)
        handler = PstCaptureJob(store.blobs)
        runner = JobRunner(store, {PST_CAPTURE: handler})
        assert runner.run(runner.submit(PST_CAPTURE, {"source_id": source})) == JobState.DONE
        handler.close()
        reader = MailReader(store.writer, store.blobs)
        ids = [r[0] for r in store.writer.execute("SELECT id FROM mail WHERE is_restored=0")]
        assert len(ids) == 296
        for mid in ids:
            value = reader.read(mid)
            assert value is not None
            rendered = render_body(value.body, mid)
            assert rendered.html.startswith("<!doctype html>") and "�" not in rendered.text
            for image in value.body.images:
                assert reader.file(mid, image.blob_hash) is not None
    finally:
        store.close()


@pytest.mark.timing
def test_sample_copy_mailbox_and_viewer_under_active_build(tmp_path: Path) -> None:
    import threading
    import time

    from mailmgr.app.assembly import open_store
    from mailmgr.app.build.worker import enqueue
    from mailmgr.app.config import Settings
    from mailmgr.app.server import create_app
    from mailmgr.core.jobs import BatchContext, BatchResult
    from mailmgr.features.ingestion.normalize import NORMALIZE, NormalizeJob

    if not SAMPLE_PST.is_file():
        pytest.skip("샘플 배포본 없음")
    pst = tmp_path / "stability-copy.pst"
    shutil.copyfile(SAMPLE_PST, pst)
    data = tmp_path / "stability-data"
    store = open_store(data)
    source = register_pst(store.writer, pst)
    capture = PstCaptureJob(store.blobs, batch_size=2)
    runner = JobRunner(store, {PST_CAPTURE: capture, NORMALIZE: NormalizeJob(store.blobs, batch_size=1)})
    assert runner.run(runner.submit(PST_CAPTURE, {"source_id": source}), max_batches=1) in {
        JobState.RUNNING,
        JobState.DONE,
    }
    capture.close()
    assert runner.run(runner.submit(NORMALIZE)) == JobState.DONE
    with store.batch() as conn:
        conn.execute("INSERT INTO triage_override SELECT id,'indexed','now' FROM mail")
    mid = store.writer.execute("SELECT id FROM mail WHERE is_restored=0 ORDER BY id LIMIT 1").fetchone()[0]
    store.close()
    entered, release = threading.Event(), threading.Event()

    class SlowBuild:
        kind = "slow"

        def run_batch(self, ctx: BatchContext, cursor: object) -> BatchResult:
            ctx.conn.execute("INSERT INTO setting VALUES('sample-build','true')")
            entered.set()
            assert release.wait(10)
            return BatchResult(None, 1, True)

    app = create_app(Settings(data_dir=data))
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        worker = app.state.worker
        worker.factory = lambda *_: {"slow": SlowBuild()}
        worker.execute(lambda own: enqueue(own, "retry", steps=[("slow", {})])).result(2)
        worker.wake()
        try:
            assert entered.wait(5)
            started = time.monotonic()
            listed = client.get("/api/mailbox")
            mailbox_seconds = time.monotonic() - started
            started = time.monotonic()
            opened = client.get(f"/api/mails/{mid}/body")
            viewer_seconds = time.monotonic() - started
            assert listed.status_code == opened.status_code == 200
            assert listed.json()["items"]
            assert mailbox_seconds < 3 and viewer_seconds < 3
            (tmp_path / "sample-response-times.json").write_text(
                json.dumps({"mailbox": mailbox_seconds, "viewer": viewer_seconds}), encoding="utf-8"
            )
        finally:
            release.set()


def test_rtf_merged_cells_become_colspan_and_rowspan() -> None:
    from mailmgr.features.viewer.rtf import rtf_html

    rtf = (
        r"{\rtf1\ansi"
        r"\trowd\cellx1000\cellx2000\cellx3000\intbl 과제\cell 구간\cell 상태\cell\row"
        # 넓은 칸 하나(\cellx 하나)가 세 열을 덮는다
        r"\trowd\cellx3000\intbl 18주차\cell\row"
        # 첫 열 세로 병합 시작, 다음 두 행은 이어짐
        r"\trowd\clvmgf\cellx1000\cellx2000\cellx3000\intbl YK4\cell 모듈\cell 납품\cell\row"
        r"\trowd\clvmrg\cellx1000\cellx2000\cellx3000\intbl\cell T-car\cell 대기\cell\row"
        r"\trowd\clvmrg\cellx1000\cellx2000\cellx3000\intbl\cell 벤치\cell 착수\cell\row"
        # 가로 병합 표시
        r"\trowd\clmgf\cellx1000\clmrg\cellx2000\cellx3000\intbl 합친칸\cell\cell 끝\cell\row"
        r"\pard 뒤 문단\par}"
    )
    soup = BeautifulSoup(rtf_html(rtf, "cp1252", {}), "lxml")
    rows = soup.find_all("tr")
    assert [len(r.find_all("td")) for r in rows] == [3, 1, 3, 2, 2, 2]
    assert rows[1].td["colspan"] == "3" and rows[1].td.get_text() == "18주차"
    assert rows[2].td["rowspan"] == "3" and rows[2].td.get_text() == "YK4"
    assert [td.get_text() for td in rows[3].find_all("td")] == ["T-car", "대기"]
    assert rows[5].td["colspan"] == "2" and rows[5].td.get_text() == "합친칸"
    assert "뒤 문단" in soup.get_text()


def test_body_document_uses_outlook_korean_font_by_default() -> None:
    """본문 문서는 브라우저 기본 글꼴(굴림 계열) 대신 Outlook과 같은 맑은 고딕을 기본으로 쓴다.

    HTML 메일이 요소에 직접 정한 글꼴은 그대로 둔다(본문 전체 기본값만 바꾼다).
    """
    plain = render_body(MailBody("plain", "한 줄\n두 줄"), 1)
    head = plain.html.split("<body>", 1)[0]
    assert "Malgun Gothic" in head and "<style>" in head
    assert "line-height:1.6" in plain.html
    rich = render_body(MailBody("html", '<p style="font-family:Arial">영문 글꼴</p>'), 1)
    assert "font-family:Arial" in rich.html
