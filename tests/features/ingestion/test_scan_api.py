"""확인: 등록된 PST와 Outlook 감시 폴더의 날짜별 메일 수를 한 요약으로(초기 구축 설계 "가져오기 시작일")."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from mailmgr.app.assembly import MIGRATIONS
from mailmgr.app.build import scan
from mailmgr.app.config import Settings
from mailmgr.app.server import create_app
from mailmgr.core.outlook import OutlookUnavailableError
from mailmgr.core.store import Store


def wait_done(client: TestClient) -> dict[str, Any]:
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        body = client.get("/api/sources/scan").json()
        if body["state"] != "running":
            return body
        time.sleep(0.1)
    raise AssertionError("확인이 끝나지 않았다")


@pytest.mark.slow
def test_scan_summarizes_pst_and_reports_outlook_unavailable(
    store: Store, sample_pst: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.migrate(MIGRATIONS)
    with store.batch() as conn:
        source = conn.execute(
            "INSERT INTO source(kind,store_record_key,display_name,status)"
            " VALUES ('outlook','S1','나','active')"
        ).lastrowid
        conn.execute(
            "INSERT INTO folder(source_id,path,folder_key,watched) VALUES (?,'받은 편지함','F1',1)", (source,)
        )

    def unavailable(launch: bool) -> object:
        assert launch is False  # 확인 때문에 Outlook을 띄우지 않는다
        raise OutlookUnavailableError("Outlook이 실행 중이 아닙니다")

    monkeypatch.setattr(scan, "connect_outlook", unavailable)
    settings = Settings(data_dir=store.data_dir, web_dist=tmp_path / "no-web")
    with TestClient(create_app(settings), base_url="http://127.0.0.1:8765") as client:
        assert client.post("/api/sources/pst", json={"paths": [str(sample_pst)]}).status_code == 200
        assert client.post("/api/sources/scan").status_code == 200
        body = wait_done(client)
        assert body["state"] == "done", body
        result = body["result"]
        pst, outlook = sorted(result["sources"], key=lambda s: s["kind"] != "pst")
        assert pst["kind"] == "pst" and pst["status"] == "ok" and pst["count"] == 296
        assert pst["oldest"] <= pst["newest"]
        assert outlook["kind"] == "outlook" and outlook["status"] == "unavailable"
        assert sum(result["days"].values()) + result["dateless"] == 296
        # 끝난 결과는 설정 화면이 다시 쓴다. 메일 내용은 담지 않는다.
        assert client.get("/api/settings/start-date").json()["scan"] == result
        assert "subject" not in str(result)


def test_scan_can_be_stopped(store: Store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store.migrate(MIGRATIONS)
    store.writer.execute(
        "INSERT INTO source(kind,path,display_name,status) VALUES ('pst','C:/none.pst','none.pst','active')"
    )
    release = []

    def slow(path: Path, stop: Any, progress: Any) -> dict[str, Any]:
        while not stop.is_set():
            time.sleep(0.01)
        release.append(True)
        raise scan.ScanStopped

    monkeypatch.setattr(scan, "count_pst", slow)
    settings = Settings(data_dir=store.data_dir, web_dist=tmp_path / "no-web")
    with TestClient(create_app(settings), base_url="http://127.0.0.1:8765") as client:
        assert client.post("/api/sources/scan").json()["state"] == "running"
        assert client.post("/api/sources/scan/stop").status_code == 200
        assert wait_done(client)["state"] == "stopped"
        assert release == [True]
