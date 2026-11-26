"""빌드한 화면의 캐시 머리글. 옛 index.html을 쓰면 고친 뒤에도 옛 화면이 뜬다(2026-11-26 e2e)."""

from pathlib import Path

from fastapi.testclient import TestClient

from mailmgr.app.config import Settings
from mailmgr.app.server import create_app


def test_index_is_revalidated_and_hashed_assets_are_immutable(tmp_path: Path) -> None:
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text('<script src="/assets/index-abc.js"></script>', encoding="utf-8")
    (dist / "assets" / "index-abc.js").write_text("1", encoding="utf-8")
    settings = Settings(data_dir=tmp_path / "data", web_dist=dist)
    with TestClient(create_app(settings), base_url="http://127.0.0.1:8765") as client:
        for path in ("/", "/index.html", "/mail/3"):
            assert client.get(path).headers.get("cache-control") == "no-cache", path
        asset = client.get("/assets/index-abc.js")
        assert asset.headers.get("cache-control") == "public, max-age=31536000, immutable"
