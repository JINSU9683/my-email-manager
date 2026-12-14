from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from mailmgr.app.assembly import open_store
from mailmgr.app.build.worker import PIPELINE, BuildWorker, enqueue
from mailmgr.app.config import Settings
from mailmgr.app.server import create_app
from mailmgr.core.jobs import BatchContext, BatchResult


def test_window_settings_and_numeric_backlog(tmp_path: Path) -> None:
    settings = Settings(data_dir=tmp_path, web_dist=tmp_path / "no-web")
    with TestClient(create_app(settings), base_url="http://127.0.0.1:8765") as client:
        assert client.get("/api/settings/interpretation-window").json() == {"start": "02:00", "end": "07:00"}
        assert (
            client.post(
                "/api/settings/interpretation-window", json={"start": "22:00", "end": "05:00"}
            ).status_code
            == 200
        )
        assert client.get("/api/settings/interpretation-window").json() == {"start": "22:00", "end": "05:00"}
        assert client.get("/api/sources").json()["interpretation"]["estimated_days"] is None
        store = open_store(tmp_path)
        with store.batch() as c:
            c.execute("INSERT INTO mail(subject,created_at) VALUES ('비공개 제목','2026-11-09')")
            c.execute(
                "INSERT INTO mail_body(mail_id,body_source,new_body_md,normalizer_version)"
                " VALUES (1,'plain','비공개 본문',1)"
            )
            c.execute(
                "INSERT INTO triage_override(mail_id,state,created_at) VALUES (1,'indexed','2026-11-09')"
            )
            bid = c.execute(
                "INSERT INTO build(kind,state,created_at) VALUES ('nightly','done','2026-11-09')"
            ).lastrowid
            c.execute(
                "INSERT INTO build_step(build_id,seq,kind,params,result)"
                " VALUES (?,0,'interpretation.recent','{}',?)",
                (
                    bid,
                    json.dumps(
                        {
                            "processed_mails": 10,
                            "elapsed_seconds": 25200,
                            "remaining_mails": 1,
                            "deferred": True,
                        }
                    ),
                ),
            )
        store.close()
        # 커밋 뒤에는 직전 값을 먼저 보이고 뒤에서 다시 센다.
        deadline = time.monotonic() + 10
        while (body := client.get("/api/sources").json())["interpretation_stale"]:
            assert time.monotonic() < deadline
            time.sleep(0.02)
        result = body["interpretation"]
        assert result["remaining_mails"] == 1
        assert result["estimated_days"] == 1
        assert result["seconds_per_mail"] == 2520
        assert "비공개" not in json.dumps(result, ensure_ascii=False)
        schedule = {
            "weekday": {"start": "22:00", "end": "22:30"},
            "weekend": {"start": "09:00", "end": "09:40"},
        }
        assert client.post("/api/settings/interpretation-schedule", json=schedule).json() == schedule
        assert client.get("/api/sources").json()["interpretation"]["estimated_days"] == 2
        assert (
            client.post(
                "/api/settings/interpretation-window",
                json={"start": "22:00", "end": "05:00"},
                headers={"Host": "evil.test"},
            ).status_code
            == 400
        )
        assert (
            client.post(
                "/api/settings/interpretation-window",
                json={"start": "22:00", "end": "05:00"},
                headers={"Origin": "http://evil.test"},
            ).status_code
            == 403
        )


def test_weekly_schedule_inherits_legacy_window_and_persists_both_groups(tmp_path: Path) -> None:
    settings = Settings(data_dir=tmp_path, web_dist=tmp_path / "no-web")
    url = "/api/settings/interpretation-schedule"
    legacy = {"start": "22:00", "end": "05:00"}
    schedule = {"weekday": legacy, "weekend": {"start": "09:00", "end": "16:00"}}
    with TestClient(create_app(settings), base_url="http://127.0.0.1:8765") as client:
        assert client.post("/api/settings/interpretation-window", json=legacy).status_code == 200
        assert client.get(url).json() == {"weekday": legacy, "weekend": legacy}
        assert client.post(url, json=schedule).json() == schedule
        invalid = {"weekday": legacy, "weekend": {"start": "09:00", "end": "09:00"}}
        assert client.post(url, json=invalid).status_code == 422

    with TestClient(create_app(settings), base_url="http://127.0.0.1:8765") as client:
        assert client.get(url).json() == schedule


@pytest.mark.parametrize(
    "body",
    [
        {"start": "02:00", "end": "02:00"},
        {"start": "2:00", "end": "07:00"},
        {"start": "24:00", "end": "05:00"},
        {"start": "02:60", "end": "07:00"},
        {"start": None, "end": "07:00"},
        {"end": "07:00"},
    ],
)
def test_window_rejects_invalid_api_values(tmp_path: Path, body: object) -> None:
    settings = Settings(data_dir=tmp_path, web_dist=tmp_path / "no-web")
    with TestClient(create_app(settings), base_url="http://127.0.0.1:8765") as client:
        assert client.post("/api/settings/interpretation-window", json=body).status_code == 422
        assert client.get("/api/settings/interpretation-window").json() == {"start": "02:00", "end": "07:00"}


@pytest.mark.parametrize("kind", ["pst_add", "nightly", "sync"])
def test_build_recent_deferred_still_renders_and_indexes(tmp_path: Path, kind: str) -> None:
    from datetime import datetime

    from features.ingestion.test_waves import factory as wave_factory
    from features.interpretation.test_recent import Clock, Models, add_mail
    from mailmgr.core.llm import LlmGateway, MemoryCredentialStore
    from mailmgr.features.interpretation.recent import RECENT, RecentJob

    store = open_store(tmp_path)
    calls = []
    add_mail(store, 1, "2026-11-09")
    # 정규화는 이 시험의 가짜 핸들러 범위 밖이다. 이미 현재 판으로 만든 본문을 쓴다.
    from mailmgr.features.ingestion.normalize import NORMALIZER_VERSION

    with store.batch() as conn:
        conn.execute("UPDATE mail_body SET normalizer_version=?", (NORMALIZER_VERSION,))
    clock = Clock()
    clock.now = datetime(2026, 11, 9, 12)
    fake = Models(clock)

    class Handler:
        def __init__(self, inner: Any) -> None:
            self.inner, self.kind = inner, inner.kind
            self.lease = getattr(inner, "lease", None)
            self._seen: set[int] = set()

        def run_batch(self, ctx: BatchContext, cursor: object) -> BatchResult:
            if ctx.job_id not in self._seen:
                calls.append(self.kind)
                self._seen.add(ctx.job_id)
            return self.inner.run_batch(ctx, cursor)

        def finish(self) -> None:
            finish = getattr(self.inner, "finish", None)
            if finish:
                finish()

    def factory(*_: Any) -> Any:
        gw = LlmGateway(MemoryCredentialStore(), fake)
        jobs = {k: Handler(job) for k, job in wave_factory(store, Settings(data_dir=tmp_path)).items()}
        jobs[RECENT] = RecentJob(store.blobs, tmp_path / "okf", lambda *_: "indexed", gw, clock=clock)
        return jobs

    try:
        assert "interpretation.recent" in PIPELINE
        assert "interpretation.files" not in PIPELINE and "interpretation.mails" not in PIPELINE
        bid = enqueue(store, kind)
        worker = BuildWorker(Settings(data_dir=tmp_path), factory)
        while worker.run_next(store):
            pass
        # 해석 단계(최근 메일·서명 정리·인물 카드)는 물결이 끝난 뒤 한 번 돈다.
        # 최근 메일은 감싸지 않아 calls에 없다.
        deferred = {RECENT, "interpretation.signatures", "interpretation.person_cards"}
        expected = [k for k in PIPELINE if k not in deferred]
        expected += [
            "interpretation.signatures",
            "interpretation.person_cards",
            "ingestion.okf_render",
            "search.index",
        ]
        assert calls == expected
        assert store.writer.execute("SELECT state FROM build WHERE id=?", (bid,)).fetchone()[0] == "done"
        result = store.writer.execute(
            "SELECT result FROM build_step WHERE build_id=? AND kind='interpretation.recent'", (bid,)
        ).fetchone()[0]
        assert json.loads(result)["deferred"] is True
        assert json.loads(result)["remaining_mails"] == 1
        assert fake.calls == []
        assert calls[-2:] == ["ingestion.okf_render", "search.index"]
    finally:
        store.close()


def test_retry_build_runs_files_then_cards_then_mails_outside_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from features.interpretation.test_recent import Clock, Models, add_mail
    from mailmgr.app import server
    from mailmgr.core.jobs import JobRunner, JobState
    from mailmgr.core.llm import LlmGateway, MemoryCredentialStore
    from mailmgr.features.interpretation.recent import RECENT, RecentJob
    from mailmgr.features.interpretation.service import FILES, MAILS, FilesJob, MailsJob
    from mailmgr.features.interpretation.thread_cards import CARDS, ThreadCardsJob

    store = open_store(tmp_path)
    add_mail(store, 1, "2026-11-09", file=True)
    store.writer.execute(
        "INSERT INTO triage_override(mail_id,state,created_at) VALUES (1,'indexed','2026-11-09')"
    )
    store.writer.execute("INSERT INTO thread(id,title) VALUES (1,'합성 검토 제목')")
    store.writer.execute("INSERT INTO thread_member VALUES (1,1,NULL,'root',0)")

    def broken(*_: Any) -> Any:
        raise RuntimeError("시험 항목 실패")

    gw = LlmGateway(MemoryCredentialStore(), broken)
    job = RecentJob(store.blobs, tmp_path / "okf", lambda *_: "indexed", gw, clock=Clock())
    runner = JobRunner(store, {RECENT: job})
    jid = runner.submit(RECENT)
    assert runner.run(jid) == JobState.DONE
    assert store.writer.execute("SELECT COUNT(*) FROM job_failure WHERE resolved=0").fetchone()[0] == 3
    assert runner.run(runner.submit(RECENT)) == JobState.DONE
    assert store.writer.execute("SELECT COUNT(*) FROM job_failure WHERE resolved=0").fetchone()[0] == 3
    bid = enqueue(store, "nightly", steps=[(RECENT, {})])
    with store.batch() as c:
        c.execute("UPDATE build SET state='done' WHERE id=?", (bid,))
        c.execute("UPDATE build_step SET job_id=? WHERE build_id=?", (jid, bid))
        c.execute(
            "UPDATE setting SET value=? WHERE key='interpretation.window'",
            (json.dumps({"start": "00:00", "end": "00:01"}),),
        )
    store.close()

    class CardModels(Models):
        def __call__(self, ep: Any, st: Any, key: Any) -> Any:
            if st.stage == "thread_card":
                from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
                from langchain_core.messages import AIMessage

                self.calls.append((st.stage, 1))
                return GenericFakeChatModel(
                    messages=iter([AIMessage('{"summary":"합성 일정","mails":[{"n":1,"line":"일정 확인"}]}')])
                )
            return super().__call__(ep, st, key)

    fake = CardModels(Clock())

    def factory(store: Any, settings: Settings) -> Any:
        good = LlmGateway(MemoryCredentialStore(), fake)
        return {
            FILES: FilesJob(store.blobs, lambda *_: "indexed", good),
            CARDS: ThreadCardsJob(tmp_path / "okf", lambda *_: "indexed", good),
            MAILS: MailsJob(tmp_path / "okf", lambda *_: "indexed", good),
        }

    monkeypatch.setattr(server, "BuildWorker", lambda settings: BuildWorker(settings, factory=factory))
    settings = Settings(data_dir=tmp_path, web_dist=tmp_path / "no-web")
    with TestClient(create_app(settings), base_url="http://127.0.0.1:8765") as client:
        failures = client.get(f"/api/builds/{bid}/failures").json()["items"]
        assert next(f["label"] for f in failures if f["item_ref"] == "thread:1") == "합성 검토 제목"
        retry = client.post(f"/api/builds/{bid}/retry", json={})
        assert retry.status_code == 200
        retry_id = retry.json()["id"]
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            builds = client.get("/api/builds/current").json()["items"]
            target = next(b for b in builds if b["id"] == retry_id)
            if target["state"] in {"done", "failed"}:
                break
            time.sleep(0.01)
        assert target["state"] == "done"
        assert [s["kind"] for s in target["steps"]] == [FILES, CARDS, MAILS]
        assert client.get(f"/api/builds/{bid}/failures").json()["items"] == []
    assert [stage for stage, _ in fake.calls] == [
        "attachment_description",
        "thread_card",
        "mail_interpretation",
    ]


def test_parallel_setting_defaults_to_sixteen_and_rejects_out_of_range(tmp_path: Path) -> None:
    """외부 API 해석 동시 처리 수(첨부 설계 "외부 API 동시 해석"). 해석 작업은 다음 묶음부터 새 값을 쓴다."""
    from mailmgr.app.interpretation import load_parallel
    from mailmgr.core.config import default_config_store

    settings = Settings(data_dir=tmp_path, web_dist=tmp_path / "no-web")
    with TestClient(create_app(settings), base_url="http://127.0.0.1:8765") as client:
        assert client.get("/api/settings/interpretation-parallel").json() == {"parallel": 16}
        assert client.post("/api/settings/interpretation-parallel", json={"parallel": 9}).json() == {
            "parallel": 9
        }
        assert client.get("/api/settings/interpretation-parallel").json() == {"parallel": 9}
        assert load_parallel(default_config_store()) == 9
        assert client.post("/api/settings/interpretation-parallel", json={"parallel": 32}).json() == {
            "parallel": 32
        }
        assert load_parallel(default_config_store()) == 32
        for bad in (0, 33, "4"):
            assert (
                client.post("/api/settings/interpretation-parallel", json={"parallel": bad}).status_code
                == 422
            )
