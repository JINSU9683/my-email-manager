"""가져오기 시작일 설정 API와 앞당길 때의 지금 가져오기(초기 구축 설계 "가져오기 시작일")."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from mailmgr.app.assembly import open_store
from mailmgr.app.config import Settings
from mailmgr.app.server import create_app
from mailmgr.core.store import Store


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    store = open_store(tmp_path / "data")
    yield store
    store.close()


@pytest.fixture
def client(store: Store, tmp_path: Path) -> Iterator[TestClient]:
    settings = Settings(data_dir=store.data_dir, web_dist=tmp_path / "no-web")
    with TestClient(create_app(settings), base_url="http://127.0.0.1:8765") as client:
        yield client


def add_source(store: Store) -> None:
    store.writer.execute(
        "INSERT INTO source(kind,path,display_name,status) VALUES ('pst','C:/mail/a.pst','a.pst','active')"
    )


def complete_setup(store: Store) -> None:
    store.writer.execute(
        "INSERT INTO setting(key,value) VALUES ('setup.completed_at',?)",
        (json.dumps("2026-11-26T00:00:00Z"),),
    )


def builds(store: Store) -> list[str]:
    return [r[0] for r in store.writer.execute("SELECT kind FROM build ORDER BY id")]


def test_defaults_include_reference_speeds(client: TestClient) -> None:
    body = client.get("/api/settings/start-date").json()
    assert body["date"] is None and body["scan"] is None
    assert body["stored"] == {"days": {}, "dateless": 0}
    assert body["speeds"]["measured"] is False
    assert body["speeds"]["capture_seconds"] > 0 and body["speeds"]["pipeline_seconds"] > 0
    assert body["first_batch"] == 200


def test_stored_mails_are_counted_by_local_day(store: Store, client: TestClient) -> None:
    store.writer.execute(
        "INSERT INTO mail(id,subject,received_at,created_at) VALUES (1,'a','2025-03-01T03:00:00Z','x'),"
        " (2,'b',NULL,'x'), (3,'c','2025-03-01T04:00:00Z','x')"
    )
    stored = client.get("/api/settings/start-date").json()["stored"]
    assert sum(stored["days"].values()) == 2 and stored["dateless"] == 1


def test_save_before_setup_only_saves(store: Store, client: TestClient) -> None:
    add_source(store)
    response = client.post("/api/settings/start-date", json={"date": "2025-01-01"})
    assert response.status_code == 200, response.text
    assert response.json() == {"date": "2025-01-01", "build": None}
    assert client.get("/api/settings/start-date").json()["date"] == "2025-01-01"
    assert builds(store) == []


def test_rejects_malformed_date(client: TestClient) -> None:
    assert client.post("/api/settings/start-date", json={"date": "2025-13-01"}).status_code == 422
    assert client.post("/api/settings/start-date", json={"date": "어제"}).status_code == 422


def test_earlier_start_after_setup_starts_import_but_later_does_not(store: Store, client: TestClient) -> None:
    add_source(store)
    complete_setup(store)
    assert client.post("/api/settings/start-date", json={"date": "2025-01-01"}).json()["build"] is None
    later = client.post("/api/settings/start-date", json={"date": "2025-06-01"}).json()
    assert later["build"] is None and builds(store) == []
    earlier = client.post("/api/settings/start-date", json={"date": "2024-01-01"}).json()
    assert earlier["build"] is not None and builds(store) == ["pst_add"]
    cleared = client.post("/api/settings/start-date", json={"date": None}).json()
    assert cleared["date"] is None and cleared["build"] is not None
