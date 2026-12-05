"""인용 진단의 다시 파싱: 저장된 원본에서 다시 정규화하고 결과를 센다(수집 설계 "인용 진단에서 다시 파싱")."""

from __future__ import annotations

import dataclasses
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mailmgr.app.build.api import build_status
from mailmgr.app.build.waves import pending_pipeline
from mailmgr.app.build.worker import BuildWorker
from mailmgr.app.config import Settings
from mailmgr.app.quote_failures_api import make_router
from mailmgr.core.events import MAIL_NORMALIZED, mark_done, unfinished
from mailmgr.core.jobs import JobRunner, JobState
from mailmgr.features.ingestion import html as html_module
from mailmgr.features.ingestion.domain.quotes import QuoteHeader
from mailmgr.features.ingestion.normalize import NORMALIZE, NormalizeJob, normalization_pending
from mailmgr.features.ingestion.okf import FORMAT_VERSION, OKF_RENDER, OkfRenderJob
from mailmgr.features.triage.service import TRIAGE

from ..viewer.test_viewer import env as env
from .test_quote_failures import capture


def fixed_parser(monkeypatch: pytest.MonkeyPatch) -> None:
    """고쳐진 파서를 흉내 낸다: 보낸 시각을 못 읽던 머리글에서 시각을 읽는다."""
    original = html_module.parse_header

    def parse(text: str) -> QuoteHeader:
        header = original(text)
        if header.sent_local is None and header.sender_address == "old@test":
            return dataclasses.replace(header, sent_local=datetime(2026, 11, 1, 9))
        return header

    monkeypatch.setattr(html_module, "parse_header", parse)


def reparse(store: object, mail_ids: list[int]) -> tuple[JobState, dict]:
    runner = JobRunner(store, {NORMALIZE: NormalizeJob(store.blobs, batch_size=1, local_tz=UTC)})  # type: ignore[arg-type]
    jid = runner.submit(NORMALIZE, {"reparse_mail_ids": mail_ids})
    state = runner.run(jid)
    cursor = store.writer.execute("SELECT cursor FROM job_checkpoint WHERE job_id=?", (jid,)).fetchone()  # type: ignore[attr-defined]
    return state, json.loads(cursor[0])


def failing(store: object, mid: int) -> int:
    return int(
        store.writer.execute(  # type: ignore[attr-defined]
            "SELECT count(*) FROM body_block WHERE mail_id=? AND kind='quote' AND quoted_mail_id IS NULL",
            (mid,),
        ).fetchone()[0]
    )


def test_reparse_renormalizes_from_raw_without_version_change(env: tuple) -> None:
    store = env[0]
    mid = capture(env)
    store.writer.commit()
    runner = JobRunner(store, {NORMALIZE: NormalizeJob(store.blobs, local_tz=UTC)})
    assert runner.run(runner.submit(NORMALIZE)) == JobState.DONE  # 수집 사건을 소비한다
    store.writer.execute("UPDATE body_block SET text_md='망가짐' WHERE mail_id=?", (mid,))
    store.writer.execute("UPDATE mail_body SET new_body_md='망가짐' WHERE mail_id=?", (mid,))
    store.writer.commit()
    # 판과 수집 사건이 그대로면 평소 정규화는 다시 하지 않는다.
    assert runner.run(runner.submit(NORMALIZE)) == JobState.DONE
    assert (
        store.writer.execute("SELECT new_body_md FROM mail_body WHERE mail_id=?", (mid,)).fetchone()[0]
        == "망가짐"
    )

    state, cursor = reparse(store, [mid])
    assert state == JobState.DONE
    assert (
        "새 본문"
        in store.writer.execute("SELECT new_body_md FROM mail_body WHERE mail_id=?", (mid,)).fetchone()[0]
    )
    assert (
        "인용 본문"
        in store.writer.execute(
            "SELECT text_md FROM body_block WHERE mail_id=? AND kind='quote'", (mid,)
        ).fetchone()[0]
    )
    assert {k: cursor[k] for k in ("after", "parsed", "fixed", "still", "errors")} == {
        "after": 1,
        "parsed": 1,
        "fixed": 0,
        "still": 1,
        "errors": 0,
    }


def test_fixed_parser_turns_failure_into_restore(env: tuple, monkeypatch: pytest.MonkeyPatch) -> None:
    store = env[0]
    mid = capture(env)
    store.writer.commit()
    assert failing(store, mid) == 1
    fixed_parser(monkeypatch)
    state, cursor = reparse(store, [mid])
    assert state == JobState.DONE
    assert failing(store, mid) == 0
    rid = store.writer.execute(
        "SELECT quoted_mail_id FROM body_block WHERE mail_id=? AND kind='quote'", (mid,)
    ).fetchone()[0]
    assert store.writer.execute("SELECT is_restored FROM mail WHERE id=?", (rid,)).fetchone()[0] == 1
    assert (cursor["parsed"], cursor["fixed"], cursor["still"], cursor["errors"]) == (1, 1, 0, 0)


def test_reparse_retries_unresolved_normalize_failure(env: tuple, monkeypatch: pytest.MonkeyPatch) -> None:
    store = env[0]
    mid = capture(env)
    conn = store.writer
    jid = conn.execute(
        "INSERT INTO job(kind,params,state,created_at) VALUES (?,'{}','done','now')", (NORMALIZE,)
    ).lastrowid
    conn.execute(
        "INSERT INTO job_failure(job_id,stage,item_ref,error,last_at)"
        " VALUES (?,'normalize',?,'예전 오류','now')",
        (jid, f"mail:{mid}"),
    )
    conn.execute("UPDATE mail_body SET normalizer_version=1 WHERE mail_id=?", (mid,))
    conn.execute("UPDATE mail SET normalization_attempted_event_id=captured_event_id WHERE id=?", (mid,))
    conn.commit()
    # 미해결 실패가 남은 메일은 판이 바뀌어도 자동 재처리에서 빠진다.
    predicate, args = normalization_pending()
    query = "SELECT 1 FROM mail m WHERE m.id=? AND " + predicate  # noqa: S608 - 기능이 공개한 고정 조건
    assert not conn.execute(query, (mid, *args)).fetchone()

    # 다시 실패하면 이번 작업의 실패로 남고 기존 결과는 그대로다.
    def broken(self: object, mail_id: int) -> None:
        raise ValueError("여전히 실패")

    with monkeypatch.context() as patch:
        patch.setattr("mailmgr.features.ingestion.normalize.Normalizer.normalize", broken)
        state, cursor = reparse(store, [mid])
    assert state == JobState.DONE
    assert (cursor["parsed"], cursor["fixed"], cursor["still"], cursor["errors"]) == (1, 0, 0, 1)
    assert (
        conn.execute(
            "SELECT count(*) FROM job_failure WHERE item_ref=? AND resolved=0", (f"mail:{mid}",)
        ).fetchone()[0]
        == 2
    )
    assert conn.execute("SELECT normalizer_version FROM mail_body WHERE mail_id=?", (mid,)).fetchone()[0] == 1

    state, cursor = reparse(store, [mid])
    assert (cursor["parsed"], cursor["still"], cursor["errors"]) == (1, 1, 0)
    assert (
        conn.execute(
            "SELECT count(*) FROM job_failure WHERE item_ref=? AND resolved=0", (f"mail:{mid}",)
        ).fetchone()[0]
        == 0
    )
    assert conn.execute("SELECT normalizer_version FROM mail_body WHERE mail_id=?", (mid,)).fetchone()[0] > 1


# --- HTTP와 빌드 큐 ---------------------------------------------------------------------------


def worker_for(tmp_path: Path) -> BuildWorker:
    settings = Settings(data_dir=tmp_path, config_dir=tmp_path / "config")
    return BuildWorker(
        settings, lambda store, _: {NORMALIZE: NormalizeJob(store.blobs, batch_size=1, local_tz=UTC)}
    )


def client_with(store: object, worker: BuildWorker) -> TestClient:
    app = FastAPI()
    app.include_router(make_router(lambda: store, lambda: worker))  # type: ignore[arg-type,return-value]
    return TestClient(app)


def two_kinds(env: tuple) -> tuple[int, int]:
    """보낸 사람 없는 인용 메일 하나와, 보낸 사람은 있고 시각이 없는 인용 메일 하나."""
    store = env[0]
    no_sent = capture(env)
    no_sender = capture(env, "nosender")
    store.writer.execute(
        "UPDATE body_block SET quote_header='Sent: 2026-11-01 09:00\nTo: x@test'"
        " WHERE mail_id=? AND kind='quote'",
        (no_sender,),
    )
    store.writer.commit()
    return no_sent, no_sender


def test_api_filter_targets_progress_duplicate_and_result(
    env: tuple, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = env[0]
    no_sent, no_sender = two_kinds(env)
    worker = worker_for(tmp_path)
    with client_with(store, worker) as client:
        listing = client.get("/api/quote-failures").json()  # 받는 사람 줄 없음 = 원본에 없음
        assert listing["mail_counts"] == {"total": 2, "sender": 1, "sent": 1, "to": 0}
        assert client.get("/api/quote-failures/reparse").json() == {"build": None}
        started = client.post("/api/quote-failures/reparse", json={"missing": "sender"})
        assert started.status_code == 200
        assert started.json()["mails"] == 1
        params = json.loads(store.writer.execute("SELECT params FROM build_step").fetchone()[0])
        assert params == {"reparse_mail_ids": [no_sender]}
        status = client.get("/api/quote-failures/reparse").json()["build"]
        assert (status["state"], status["done"], status["total"]) == ("queued", 0, 1)
        # 대기·진행 중 두 번째 요청은 거절한다. 빌드는 하나뿐이다.
        again = client.post("/api/quote-failures/reparse", json={})
        assert again.status_code == 409
        assert store.writer.execute("SELECT count(*) FROM build").fetchone()[0] == 1
        assert worker.run_next(store)
        status = client.get("/api/quote-failures/reparse").json()["build"]
        assert status["state"] == "done"
        assert (status["done"], status["total"]) == (1, 1)
        assert status["result"] == {"parsed": 1, "fixed": 0, "still": 1, "errors": 0}
        # 상단 상태 배지의 빌드 진행 표도 같은 빌드를 보인다.
        shown = build_status(store, status["id"])
        assert (shown["kind"], shown["state"], shown["steps"][0]["progress_done"]) == (
            "quote_reparse",
            "done",
            1,
        )
        # 끝난 뒤에는 다시 요청할 수 있다. 원래 머리글이 보낸 사람 없는 메일만 대상이었다.
        fixed_parser(monkeypatch)
        assert client.post("/api/quote-failures/reparse", json={"mail_ids": [no_sent]}).json()["mails"] == 1
        params = json.loads(
            store.writer.execute("SELECT params FROM build_step ORDER BY id DESC LIMIT 1").fetchone()[0]
        )
        assert params == {"reparse_mail_ids": [no_sent]}
        assert worker.run_next(store)
        status = client.get("/api/quote-failures/reparse").json()["build"]
        assert status["result"] == {"parsed": 1, "fixed": 1, "still": 0, "errors": 0}
        assert [item["mail_id"] for item in client.get("/api/quote-failures").json()["items"]] == [no_sender]
        # 대상이 없거나 목록에 없는 메일이면 409, 형식이 틀리면 422다.
        assert client.post("/api/quote-failures/reparse", json={"mail_ids": [no_sent]}).status_code == 409
        assert client.post("/api/quote-failures/reparse", json={"missing": "bad"}).status_code == 422


def test_reparse_records_downstream_events(
    env: tuple, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = env[0]
    mid = capture(env)
    other = capture(env, "other")
    conn = store.writer
    # 하류 단계가 이미 두 메일을 모두 처리한 상태를 흉내 낸다.
    stages = [(TRIAGE, {MAIL_NORMALIZED}, "1"), (OKF_RENDER, OkfRenderJob.TYPES, str(FORMAT_VERSION))]
    for stage, types, version in stages:
        mark_done(conn, stage, [mid, other], types, version)
    conn.commit()
    last = conn.execute("SELECT COALESCE(MAX(id),0) FROM event").fetchone()[0]

    def waiting(stage: str, types: object, version: str) -> set[int]:
        predicate, args = unfinished(stage, types, version)  # type: ignore[arg-type]
        query = "SELECT m.id FROM mail m WHERE " + predicate  # noqa: S608 - 기능이 공개한 고정 조건
        return {int(r[0]) for r in conn.execute(query, args)}

    assert all(not waiting(*stage) & {mid, other} for stage in stages)
    worker = worker_for(tmp_path)
    fixed_parser(monkeypatch)
    with client_with(store, worker) as client:
        assert client.post("/api/quote-failures/reparse", json={"mail_ids": [mid]}).status_code == 200
        assert worker.run_next(store)
    events = [
        (row[0], json.loads(row[1])["mail_id"])
        for row in conn.execute("SELECT type,payload FROM event WHERE id>? ORDER BY id", (last,))
    ]
    rid = conn.execute("SELECT id FROM mail WHERE is_restored=1").fetchone()[0]
    assert ("mail.normalized", mid) in events and ("mail.normalized", rid) in events
    assert all(mail_id != other for _, mail_id in events)
    # 다음 빌드가 다시 정규화된 메일과 새 복원 메일의 하류(등재 판정·OKF·색인)를 잇는다.
    for stage in stages:
        assert {mid, rid} <= waiting(*stage) and other not in waiting(*stage)
    assert rid in conn.execute("SELECT mail_id FROM thread_member WHERE mail_id=?", (rid,)).fetchone()
    assert mid in pending_pipeline(conn, 100)
