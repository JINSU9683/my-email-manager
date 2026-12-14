from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from mailmgr.app.assembly import MIGRATIONS
from mailmgr.app.config import Settings
from mailmgr.app.server import create_app
from mailmgr.core.config import ConfigStore
from mailmgr.core.file_skip import SKIP_SETTING
from mailmgr.core.store import Store, now_utc
from mailmgr.features.ingestion.domain.props import PR_BODY, MessageBag, Prop


def test_viewer_text_for_skipped(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    config_dir = tmp_path / "config"
    config = ConfigStore(config_dir)
    config.set(SKIP_SETTING, ["xlsx"])

    store = Store(data_dir, config=config)
    store.migrate(MIGRATIONS)
    now = now_utc()
    try:
        raw_bytes = MessageBag(props={PR_BODY: Prop(0x001F, "본문".encode("utf-16-le"))}).to_bytes()
        raw_hash = store.blobs.put(raw_bytes)
        h_unextracted = store.blobs.put(b"unextracted-xlsx")
        h_extracted = store.blobs.put(b"already-extracted-xlsx")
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
                " VALUES (1, ?, '견적', '홍길동', 'hong@example.test', '2026-12-10T01:00:00Z',"
                " '2026-12-10T01:00:00Z', ?)",
                (raw_id, now),
            )
            conn.execute(
                "INSERT INTO mail_body (mail_id, body_source, new_body_md, signature_md, normalizer_version)"
                " VALUES (1, 'plain', '본문', '', 1)"
            )
            conn.execute(
                "INSERT INTO triage_result (mail_id, state, decided_by, decided_at)"
                " VALUES (1, 'indexed', 'rule', ?)",
                (now,),
            )
            cur1 = conn.execute(
                "INSERT INTO attachment"
                " (mail_id, ordinal, filename, mime, size, blob_hash, method, is_inline)"
                " VALUES (1, 0, 'new.xlsx', 'application/octet-stream', 16, ?, 'file', 0)",
                (h_unextracted,),
            )
            aid_unextracted = int(cur1.lastrowid or 0)
            cur2 = conn.execute(
                "INSERT INTO attachment"
                " (mail_id, ordinal, filename, mime, size, blob_hash, method, is_inline)"
                " VALUES (1, 1, 'old.xlsx', 'application/octet-stream', 22, ?, 'file', 0)",
                (h_extracted,),
            )
            aid_extracted = int(cur2.lastrowid or 0)
            conn.execute(
                "INSERT INTO attachment_text"
                " (blob_hash, status, text_md, extractor, extractor_version, created_at)"
                " VALUES (?, 'done', '이미 뽑은 기존 글자', 'openpyxl', 1, ?)",
                (h_extracted, now),
            )
    finally:
        store.close()

    settings = Settings(data_dir=data_dir, config_dir=config_dir, web_dist=tmp_path / "no")
    with TestClient(create_app(settings), base_url="http://127.0.0.1:8765") as client:
        # 1) 뽑은 글자가 없는 뺀 첨부 → {"skipped": true, "message": "색인에서 뺀 형식"}
        res1 = client.get(f"/api/mails/1/attachments/{aid_unextracted}/text")
        assert res1.status_code == 200
        assert res1.json() == {"skipped": True, "message": "색인에서 뺀 형식"}

        # 내려받기는 그대로 된다.
        dl = client.get(f"/api/mails/1/attachments/{aid_unextracted}")
        assert dl.status_code == 200
        assert dl.content == b"unextracted-xlsx"

        # 2) 이미 뽑은 글자가 있는 뺀 첨부 → 기존 글자를 그대로 보인다.
        res2 = client.get(f"/api/mails/1/attachments/{aid_extracted}/text")
        assert res2.status_code == 200
        assert "이미 뽑은 기존 글자" in res2.text
