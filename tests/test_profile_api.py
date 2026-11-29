"""적재 쓰기 잠금과 분리된 프로필 API."""

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mailmgr.app.assembly import open_store
from mailmgr.app.profile_api import make_router
from mailmgr.core.store import Store


@pytest.fixture
def profile_api(tmp_path: Path) -> Iterator[tuple[Store, TestClient]]:
    store = open_store(tmp_path / "data", tmp_path / "config")
    app = FastAPI()
    app.include_router(make_router(lambda: store))
    with TestClient(app) as client:
        yield store, client
    store.close()


def test_profile_api_get_put(profile_api: tuple[Store, TestClient]) -> None:
    _, client = profile_api
    assert client.get("/api/settings/profile").json() == {
        "names": [],
        "addresses": [],
        "work": "",
        "detected_names": [],
        "detected_addresses": [],
    }
    response = client.put("/api/settings/profile", json={"names": ["나"], "addresses": ["ME@X"]})
    assert response.status_code == 200
    assert response.json()["addresses"] == ["me@x"]
    assert client.get("/api/settings/profile").json()["names"] == ["나"]
    response = client.put(
        "/api/settings/profile", json={"names": ["나"], "addresses": ["me@x"], "work": "인버터 시험 담당"}
    )
    assert response.json()["work"] == "인버터 시험 담당"
    assert client.put("/api/settings/profile", json={"work": "가" * 201}).status_code == 422


def test_profile_put_rejects_bad_address_with_field(profile_api: tuple[Store, TestClient]) -> None:
    _, client = profile_api
    response = client.put("/api/settings/profile", json={"addresses": ["bad"]})
    assert response.status_code == 422
    assert "addresses" in str(response.json()["detail"])


def test_profile_saves_while_build_running(profile_api: tuple[Store, TestClient]) -> None:
    store, client = profile_api
    store.writer.execute("BEGIN IMMEDIATE")
    try:
        response = client.put("/api/settings/profile", json={"names": ["나"], "addresses": ["me@x"]})
        assert response.status_code == 200
    finally:
        store.writer.rollback()
