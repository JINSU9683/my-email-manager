"""판단함 API의 이벤트 루프 비차단과 쓰기 잠금 대기 초과 시 복원력 시험."""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from mailmgr.app import server
from mailmgr.app.assembly import open_store
from mailmgr.app.build.worker import BuildWorker
from mailmgr.app.config import Settings
from mailmgr.app.search_runtime import SearchRuntime
from mailmgr.core.store import Store
from mailmgr.core.store import db as store_db


def _seed_decisions(data_dir: Path) -> int:
    store = open_store(data_dir)
    try:
        with store.batch() as conn:
            conn.execute(
                "INSERT INTO mail(id,subject,sender_address,received_at,sent_at,created_at)"
                " VALUES (1,'판단 대상','sender@example.test','2026-11-09T09:00:00Z',"
                "'2026-11-09T09:00:00Z','2026-11-09T09:00:00Z')"
            )
            conn.execute(
                "INSERT INTO mail(id,subject,sender_address,received_at,sent_at,created_at)"
                " VALUES (2,'대기 대상','waiting@example.test','2026-11-09T09:05:00Z',"
                "'2026-11-09T09:05:00Z','2026-11-09T09:05:00Z')"
            )
            shown_id = int(
                conn.execute(
                    "INSERT INTO decision_request"
                    "(kind,group_key,title,default_state,status,created_at,shown_at,expires_at)"
                    " VALUES ('triage_sender','sender@example.test','sender@example.test','indexed',"
                    "'open','2026-11-09T09:00:00Z','2026-11-09T09:00:00Z','2026-11-16T09:00:00Z')"
                ).lastrowid
                or 0
            )
            conn.execute(
                "INSERT INTO decision_request_mail(request_id,mail_id,reason) VALUES (?,1,'llm_unsure')",
                (shown_id,),
            )
            waiting_id = int(
                conn.execute(
                    "INSERT INTO decision_request"
                    "(kind,group_key,title,default_state,status,created_at)"
                    " VALUES ('triage_sender','waiting@example.test','waiting@example.test','indexed',"
                    "'open','2026-11-09T09:05:00Z')"
                ).lastrowid
                or 0
            )
            conn.execute(
                "INSERT INTO decision_request_mail(request_id,mail_id,reason) VALUES (?,2,'llm_unsure')",
                (waiting_id,),
            )
        return shown_id
    finally:
        store.close()


def _wait_for_gate_waiter(db_path: Path, timeout: float = 5.0) -> bool:
    gate = store_db._gate(db_path)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with gate.cond:
            if gate.waiting > 0:
                return True
        time.sleep(0.01)
    return False


@pytest.mark.timing
def test_decisions_does_not_block_event_loop_or_500_when_write_locked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """background 트랜잭션이 열려 있어도 /api/decisions는 루프를 막지 않고 500 없이 목록을 돌려준다."""
    data_dir = tmp_path / "data"
    config_dir = tmp_path / "config"
    shown_id = _seed_decisions(data_dir)

    monkeypatch.setattr(SearchRuntime, "start_warmup", lambda self: None)
    monkeypatch.setattr(BuildWorker, "start", lambda self: None)
    monkeypatch.setattr(store_db, "WRITE_WAIT_S", 1.0)

    bg_entered = threading.Event()
    bg_release = threading.Event()

    def hold_background_tx() -> None:
        bg = Store(data_dir, background=True)
        try:
            with bg.batch():
                bg_entered.set()
                bg_release.wait(timeout=10.0)
        finally:
            bg.close()

    bg_thread = threading.Thread(target=hold_background_tx)
    bg_thread.start()
    try:
        assert bg_entered.wait(timeout=5.0), "background 트랜잭션이 시작되지 않았습니다"
        settings = Settings(data_dir=data_dir, config_dir=config_dir, web_dist=tmp_path / "no-web")
        with (
            caplog.at_level(logging.WARNING, logger="mailmgr.features.triage.api"),
            TestClient(
                server.create_app(settings),
                base_url="http://127.0.0.1:8765",
                raise_server_exceptions=False,
            ) as client,
        ):
            result: dict[str, Any] = {}

            def call_decisions() -> None:
                result["response"] = client.get("/api/decisions")

            req_thread = threading.Thread(target=call_decisions)
            req_thread.start()
            try:
                assert _wait_for_gate_waiter(data_dir / "mail.db"), "쓰기 대기에 진입하지 않았습니다"
                started = time.perf_counter()
                probe = client.get("/api/settings/interpretation-parallel")
                elapsed = time.perf_counter() - started
                assert probe.status_code == 200
                assert elapsed < 0.3, f"이벤트 루프가 {elapsed:.3f}초 막혔습니다"
            finally:
                req_thread.join(timeout=10.0)

            res = result["response"]
            assert res.status_code == 200
            body = res.json()
            assert [item["id"] for item in body["items"]] == [shown_id]
            assert body["waiting"] == 1
            assert any(
                getattr(rec, "safe_event", None) == "decisions_surface_skipped" for rec in caplog.records
            )
    finally:
        bg_release.set()
        bg_thread.join(timeout=10.0)


@pytest.mark.timing
def test_decision_answer_does_not_block_event_loop_when_write_locked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """적재 background 트랜잭션으로 쓰기 대기가 걸려도 판단 응답이 루프를 막지 않고 시간 초과 오류를 낸다."""
    data_dir = tmp_path / "data"
    config_dir = tmp_path / "config"
    shown_id = _seed_decisions(data_dir)

    monkeypatch.setattr(SearchRuntime, "start_warmup", lambda self: None)
    monkeypatch.setattr(BuildWorker, "start", lambda self: None)
    monkeypatch.setattr(store_db, "WRITE_WAIT_S", 1.0)

    bg_entered = threading.Event()
    bg_release = threading.Event()

    def hold_background_tx() -> None:
        bg = Store(data_dir, background=True)
        try:
            with bg.batch():
                bg_entered.set()
                bg_release.wait(timeout=10.0)
        finally:
            bg.close()

    bg_thread = threading.Thread(target=hold_background_tx)
    bg_thread.start()
    try:
        assert bg_entered.wait(timeout=5.0), "background 트랜잭션이 시작되지 않았습니다"
        settings = Settings(data_dir=data_dir, config_dir=config_dir, web_dist=tmp_path / "no-web")
        with TestClient(
            server.create_app(settings),
            base_url="http://127.0.0.1:8765",
            raise_server_exceptions=False,
        ) as client:
            result: dict[str, Any] = {}
            origin = {"Origin": "http://127.0.0.1:8765"}

            def call_answer() -> None:
                result["response"] = client.post(
                    f"/api/decisions/{shown_id}/answer",
                    json={"choice": "excluded"},
                    headers=origin,
                )

            req_thread = threading.Thread(target=call_answer)
            req_thread.start()
            try:
                assert _wait_for_gate_waiter(data_dir / "mail.db"), "쓰기 대기에 진입하지 않았습니다"
                started = time.perf_counter()
                probe = client.get("/api/settings/interpretation-parallel")
                elapsed = time.perf_counter() - started
                assert probe.status_code == 200
                assert elapsed < 0.3, f"이벤트 루프가 {elapsed:.3f}초 막혔습니다"
            finally:
                req_thread.join(timeout=10.0)

            assert result["response"].status_code == 500
    finally:
        bg_release.set()
        bg_thread.join(timeout=10.0)
