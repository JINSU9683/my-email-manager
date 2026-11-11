from fastapi.testclient import TestClient

from mailmgr.features.ingestion.normalize import Normalizer

from ..ingestion.synth import put
from .test_viewer import env as env
from .test_viewer import synthetic, viewer_app


def test_external_image_setting_default_block_override_and_persistence(env: tuple) -> None:
    store, cap, scan, folder = env
    mid = put(
        cap,
        scan,
        folder,
        synthetic('<img src="https://track.test/pixel"><img src="http://track.test/plain">'),
    )
    client = TestClient(viewer_app(store))
    endpoint = "/api/settings/viewer"
    assert client.get(endpoint).json() == {"block_external_images": False}
    body = client.get(f"/api/mails/{mid}/body")
    assert "https:" in body.headers["content-security-policy"]
    assert "https://track.test/pixel" in body.text and "http://track.test/plain" not in body.text
    assert client.get(f"/api/mails/{mid}").json()["external_allowed"]
    assert client.post(endpoint, json={"block_external_images": True}).status_code == 200
    body = client.get(f"/api/mails/{mid}/body")
    assert "https:" not in body.headers["content-security-policy"]
    assert "track.test" not in body.text
    assert not client.get(f"/api/mails/{mid}").json()["external_allowed"]
    assert "https://track.test/pixel" in client.get(f"/api/mails/{mid}/body?external=1").text
    assert TestClient(viewer_app(store)).get(endpoint).json() == {"block_external_images": True}
    assert client.post(endpoint, json={"block_external_images": "false"}).status_code == 422
    assert client.post(endpoint, json={"block_external_images": False, "other": True}).status_code == 422
    assert client.post(endpoint, json={"block_external_images": False}).status_code == 200
    assert "https://track.test/pixel" in client.get(f"/api/mails/{mid}/body").text


def test_restored_quote_images_and_parent_original(env: tuple) -> None:
    from mailmgr.features.ingestion.domain.props import (
        PR_ATTACH_CONTENT_ID,
        PR_ATTACH_LONG_FILENAME,
        PR_ATTACH_MIME_TAG,
        AttachmentBag,
    )

    from ..ingestion.synth import u
    from .test_viewer import PNG

    store, cap, scan, folder = env
    digest = store.blobs.put(PNG)
    image = AttachmentBag(
        {
            PR_ATTACH_CONTENT_ID: u("quoted"),
            PR_ATTACH_LONG_FILENAME: u("q.png"),
            PR_ATTACH_MIME_TAG: u("image/png"),
        },
        blob_hash=digest,
        size=len(PNG),
    )
    raw = (
        '<p>새 본문</p><div id="divRplyFwdMsg">From: old@example.test<br>'
        'Subject: 인용 제목</div><p>이전 본문<img src="cid:quoted"></p>'
    )
    mid = put(cap, scan, folder, synthetic(raw, attachments=[image]))
    Normalizer(store.writer, store.blobs).normalize(mid)
    restored = store.writer.execute("SELECT id FROM mail WHERE is_restored=1").fetchone()[0]
    client = TestClient(viewer_app(store))
    for mail_id in (mid, restored):
        body = client.get(f"/api/mails/{mail_id}/body").text
        assert f"/api/mails/{mail_id}/images/{digest}" in body
        assert "img:" not in body and "cid:" not in body
        assert client.get(f"/api/mails/{mail_id}/images/{digest}").content == PNG
    unknown = store.blobs.put(PNG + b"unrelated")
    assert client.get(f"/api/mails/{restored}/images/{unknown}").status_code == 404
    store.writer.execute("UPDATE attachment SET blob_hash=NULL WHERE mail_id=?", (mid,))
    assert client.get(f"/api/mails/{restored}/images/{digest}").content == PNG
    store.writer.execute("UPDATE attachment SET blob_hash=? WHERE mail_id=?", (digest, mid))
    store.writer.execute("DELETE FROM body_image WHERE mail_id=?", (mid,))
    assert client.get(f"/api/mails/{restored}/images/{digest}").content == PNG
