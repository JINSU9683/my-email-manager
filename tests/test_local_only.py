"""SECURITY.md의 로컬 웹앱 보호: 127.0.0.1 바인딩, Host·Origin 검사."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from mailmgr.app.config import BIND_HOST, Settings
from mailmgr.app.server import create_app


@pytest.fixture
def client(tmp_path: Path) -> Iterator[TestClient]:
    settings = Settings(port=8765, data_dir=tmp_path, web_dist=tmp_path / "no-web")
    with TestClient(create_app(settings), base_url="http://127.0.0.1:8765") as value:
        yield value


def test_bind_host_is_loopback() -> None:
    assert BIND_HOST == "127.0.0.1"


def test_health_from_same_origin(client: TestClient) -> None:
    res = client.get("/api/health", headers={"Origin": "http://127.0.0.1:8765"})
    assert res.status_code == 200
    assert res.json()["status"] == "ok"


def test_localhost_host_is_allowed(client: TestClient) -> None:
    assert client.get("/api/health", headers={"Host": "localhost:8765"}).status_code == 200


def test_request_without_origin_is_allowed(client: TestClient) -> None:
    # 작업 스케줄러 CLI처럼 브라우저가 아닌 클라이언트
    assert client.get("/api/health").status_code == 200


@pytest.mark.parametrize(
    "host", ["evil.example.com", "evil.example.com:8765", "127.0.0.1:9999", "192.168.0.5:8765"]
)
def test_foreign_host_is_rejected(client: TestClient, host: str) -> None:
    # DNS 리바인딩: 공격자 도메인이 127.0.0.1을 가리켜도 Host 헤더는 공격자 도메인이다.
    assert client.get("/api/health", headers={"Host": host}).status_code == 400


@pytest.mark.parametrize("origin", ["http://evil.example.com", "http://localhost:5173", "null"])
def test_foreign_origin_is_rejected(client: TestClient, origin: str) -> None:
    assert client.get("/api/health", headers={"Origin": origin}).status_code == 403


def test_cross_site_post_without_origin_is_rejected(client: TestClient) -> None:
    res = client.post("/api/health", headers={"Sec-Fetch-Site": "cross-site"})
    assert res.status_code == 403


def test_dev_mode_allows_vite_origin(tmp_path: Path) -> None:
    settings = Settings(port=8765, data_dir=tmp_path, web_dist=tmp_path / "no-web", dev=True)
    with TestClient(create_app(settings), base_url="http://127.0.0.1:8765") as client:
        assert client.get("/api/health", headers={"Origin": "http://localhost:5173"}).status_code == 200
