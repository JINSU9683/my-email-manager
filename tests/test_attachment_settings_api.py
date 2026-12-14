from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from mailmgr.app.assembly import MIGRATIONS
from mailmgr.app.config import Settings
from mailmgr.app.server import create_app
from mailmgr.core.store import Store, now_utc


def _seed_attachments(data_dir: Path) -> None:
    store = Store(data_dir)
    store.migrate(MIGRATIONS)
    now = now_utc()
    try:
        with store.batch() as conn:
            for mid, state in ((1, "indexed"), (2, "record_only"), (3, "excluded")):
                conn.execute(
                    "INSERT INTO mail (id, subject, received_at, is_restored, created_at)"
                    " VALUES (?, ?, ?, 0, ?)",
                    (mid, f"메일 {mid}", now, now),
                )
                conn.execute(
                    "INSERT INTO triage_result (mail_id, state, decided_by, decided_at)"
                    " VALUES (?, ?, 'rule', ?)",
                    (mid, state, now),
                )
            rows = [
                (1, 0, "a.pdf", "h_pdf_1"),
                (1, 1, "B.PDF", "h_pdf_2"),
                (1, 2, "sheet.xlsx", "h_xlsx"),
                (2, 0, "README", "h_noext"),
                # 제외 메일의 첨부는 counts에 세지 않는다
                (3, 0, "skip.doc", "h_excluded"),
            ]
            for mid, ordinal, name, digest in rows:
                conn.execute(
                    "INSERT INTO attachment"
                    " (mail_id, ordinal, filename, mime, size, blob_hash, method, is_inline)"
                    " VALUES (?, ?, ?, 'application/octet-stream', 10, ?, 'file', 0)",
                    (mid, ordinal, name, digest),
                )
    finally:
        store.close()


def test_invalid_extension_rejected(tmp_path: Path) -> None:
    settings = Settings(data_dir=tmp_path / "data", config_dir=tmp_path / "config", web_dist=tmp_path / "no")
    with TestClient(create_app(settings), base_url="http://127.0.0.1:8765") as client:
        res = client.put("/api/settings/attachments", json={"skip_extensions": [".x", "X", "PDF"]})
        assert res.status_code == 200
        assert res.json()["skip_extensions"] == ["pdf", "x"]

        for bad in (["a b"], ["abcdefghijk"], [""], ["."], ["a.b"]):
            bad_res = client.put("/api/settings/attachments", json={"skip_extensions": bad})
            assert bad_res.status_code == 422


def test_settings_roundtrip_and_counts(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    _seed_attachments(data_dir)
    settings = Settings(data_dir=data_dir, config_dir=tmp_path / "config", web_dist=tmp_path / "no")
    with TestClient(create_app(settings), base_url="http://127.0.0.1:8765") as client:
        first = client.get("/api/settings/attachments")
        assert first.status_code == 200
        assert first.json() == {
            "skip_extensions": [],
            "counts": {"": 1, "pdf": 2, "xlsx": 1},
        }

        updated = client.put("/api/settings/attachments", json={"skip_extensions": [".XLSX", "pdf"]})
        assert updated.status_code == 200
        assert updated.json() == {
            "skip_extensions": ["pdf", "xlsx"],
            "counts": {"": 1, "pdf": 2, "xlsx": 1},
            "newly_skipped": 3,
            "reopened": 0,
        }

        reopened = client.put("/api/settings/attachments", json={"skip_extensions": ["xlsx"]})
        assert reopened.status_code == 200
        assert reopened.json() == {
            "skip_extensions": ["xlsx"],
            "counts": {"": 1, "pdf": 2, "xlsx": 1},
            "newly_skipped": 0,
            "reopened": 2,
        }

        after = client.get("/api/settings/attachments")
        assert after.status_code == 200
        assert after.json()["skip_extensions"] == ["xlsx"]
