"""작은 실제 저장소에서 단계별 잔여 수와 실행기 진행률의 일치를 확인한다."""

from __future__ import annotations

from contextlib import closing
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from features.attachments.test_office_job import FakeOffice
from features.ingestion.test_waves import add_raw
from features.interpretation.test_recent import Clock, Models, add_mail
from features.search.conftest import FakeEmbedding
from mailmgr.app.assembly import open_store, pin_embedding
from mailmgr.app.build.worker import enqueue
from mailmgr.app.config import Settings
from mailmgr.app.server import create_app
from mailmgr.core.jobs import GpuLease, JobHandler, JobRunner, JobState
from mailmgr.core.store import Store
from mailmgr.features.attachments.lineage import LineageJob
from mailmgr.features.attachments.office import OfficeJob
from mailmgr.features.attachments.service import ExtractJob, Extractor
from mailmgr.features.ingestion.normalize import NormalizeJob
from mailmgr.features.ingestion.okf import OkfRenderJob
from mailmgr.features.interpretation.recent import RecentJob
from mailmgr.features.interpretation.service import FilesJob, MailsJob
from mailmgr.features.search.service import IndexJob
from mailmgr.features.triage.service import TriageJob, current_state


def progress(store: Store, handler: JobHandler, params: dict | None = None) -> list[int]:
    runner = JobRunner(store, {handler.kind: handler})
    jid = runner.submit(handler.kind, params)
    values = []
    for _ in range(100):
        state = runner.run(jid, max_batches=1)
        row = runner._load(jid)
        assert state != JobState.FAILED, row["error"]
        assert row["progress_total"] is not None
        values.append(row["progress_total"] - row["progress_done"])
        if state == JobState.DONE:
            break
    assert state == JobState.DONE
    assert values[-1] == 0
    assert values[0] > 0
    assert values == sorted(values, reverse=True)
    return values


@pytest.mark.parametrize("kind", ["normalize", "wave", "triage", "reapply", "extract", "okf", "index"])
def test_pipeline_remaining_decreases_and_total_matches(tmp_path: Path, kind: str) -> None:
    with closing(open_store(tmp_path)) as store:
        for mid in range(1, 4):
            add_raw(store, mid)
        normalize = NormalizeJob(store.blobs, batch_size=1)
        if kind in {"normalize", "wave"}:
            values = progress(store, normalize, {"wave_limit": 2} if kind == "wave" else None)
            if kind == "wave":
                assert values == [1, 0]
            return
        runner = JobRunner(store, {normalize.kind: normalize})
        runner.run(runner.submit(normalize.kind))
        triage = TriageJob(None, batch_size=1)
        if kind in {"triage", "reapply"}:
            progress(store, triage, {"reapply": True} if kind == "reapply" else None)
            return
        runner = JobRunner(store, {triage.kind: triage})
        runner.run(runner.submit(triage.kind))
        if kind == "extract":
            handler = ExtractJob(store.blobs, current_state, batch_size=1)
        elif kind == "okf":
            handler = OkfRenderJob(tmp_path / "okf", current_state, batch_size=1)
        else:
            fake = FakeEmbedding()
            handler = IndexJob(
                fake,
                current_state,
                pin_embedding,
                GpuLease({"embedding": fake.unload}),
                tokenize=lambda text: text,
                batch_size=1,
            )
        progress(store, handler)


def test_office_remaining_uses_hash_cursor(tmp_path: Path) -> None:
    with closing(open_store(tmp_path)) as store:
        for mid in range(1, 4):
            digest = store.blobs.put(f"wrapped-{mid}".encode())
            with store.batch() as conn:
                conn.execute("INSERT INTO mail(id,created_at) VALUES (?,'2026-01-01')", (mid,))
                conn.execute(
                    "INSERT INTO attachment(mail_id,ordinal,filename,blob_hash,method)"
                    " VALUES (?,0,'a.doc',?,'file')",
                    (mid, digest),
                )
                Extractor(conn, store.blobs, lambda *_: "indexed").process_mail(mid)
        handler = OfficeJob(
            store.blobs, lambda *_: "indexed", FakeOffice(), tmp_path, lambda _: True, timeout=0.1
        )
        assert progress(store, handler) == [2, 1, 0, 0]


def test_lineage_finishes_in_one_batch_with_zero_remaining(tmp_path: Path) -> None:
    with closing(open_store(tmp_path)) as store:
        handler = LineageJob(current_state)
        runner = JobRunner(store, {handler.kind: handler})
        jid = runner.submit(handler.kind)
        assert runner.run(jid, max_batches=1) == JobState.DONE
        row = runner._load(jid)
        assert (row["progress_done"], row["progress_total"]) == (0, 0)


@pytest.mark.slow
def test_recent_remaining_excludes_deferred_mails(tmp_path: Path) -> None:
    from mailmgr.core.llm import LlmGateway, MemoryCredentialStore

    with closing(open_store(tmp_path)) as store:
        for mid in range(1, 52):
            add_mail(store, mid, "2026-11-09")
        clock = Clock()
        gw = LlmGateway(MemoryCredentialStore(), tmp_path / "logs", Models(clock))
        handler = RecentJob(store.blobs, tmp_path / "okf", lambda *_: "indexed", gw, clock=clock)
        assert progress(store, handler) == [1, 0]
        clock.now = clock.now.replace(hour=12)
        runner = JobRunner(store, {handler.kind: handler})
        jid = runner.submit(handler.kind)
        assert runner.run(jid) == JobState.DONE
        assert runner._load(jid)["progress_total"] == 0


@pytest.mark.parametrize("kind", ["files", "mails"])
def test_interpretation_done_has_zero_remaining(tmp_path: Path, kind: str) -> None:
    with closing(open_store(tmp_path)) as store:
        handler = (
            FilesJob(store.blobs, lambda *_: "indexed", None)
            if kind == "files"
            else MailsJob(tmp_path / "okf", lambda *_: "indexed", None)
        )
        runner = JobRunner(store, {handler.kind: handler})
        jid = runner.submit(handler.kind)
        assert runner.run(jid) == JobState.DONE
        row = runner._load(jid)
        assert (row["progress_done"], row["progress_total"]) == (0, 0)


@pytest.mark.parametrize("kind", ["files", "mails"])
def test_individual_interpretation_reports_unknown_until_done(tmp_path: Path, kind: str) -> None:
    from mailmgr.core.llm import LlmGateway, MemoryCredentialStore

    with closing(open_store(tmp_path)) as store:
        add_mail(store, 1, "2026-11-09", file=kind == "files")
        gw = LlmGateway(MemoryCredentialStore(), tmp_path / "logs", Models(Clock()))
        handler = (
            FilesJob(store.blobs, lambda *_: "indexed", gw)
            if kind == "files"
            else MailsJob(tmp_path / "okf", lambda *_: "indexed", gw)
        )
        runner = JobRunner(store, {handler.kind: handler})
        jid = runner.submit(handler.kind)
        assert runner.run(jid, max_batches=1) == JobState.RUNNING
        assert runner._load(jid)["progress_total"] is None
        assert runner.run(jid) == JobState.DONE
        row = runner._load(jid)
        assert (row["progress_done"], row["progress_total"]) == (1, 1)


def test_hourly_api_reports_skips_and_logs(tmp_path: Path) -> None:
    with closing(open_store(tmp_path)) as store:
        bid = enqueue(store, "initial")
        with store.batch() as conn:
            conn.execute("UPDATE build SET state='paused' WHERE id=?", (bid,))
    with TestClient(create_app(Settings(data_dir=tmp_path)), base_url="http://127.0.0.1:8765") as client:
        assert client.get("/api/builds/current").json()["hourly_skipped"] is None
        for count in (1, 2):
            assert client.post("/api/runs/hourly").json() == {"id": None, "status": "skipped"}
            value = client.get("/api/builds/current").json()["hourly_skipped"]
            assert value["count"] == count and value["build_id"] == bid
        assert "hourly skipped" in (tmp_path / "logs/run.log").read_text()


@pytest.mark.parametrize("kind", ["normalize", "triage", "extract"])
def test_retry_remaining_counts_only_original_job_and_cursor(tmp_path: Path, kind: str) -> None:
    with closing(open_store(tmp_path)) as store:
        for mid in range(1, 4):
            add_raw(store, mid)
        if kind != "normalize":
            handler = NormalizeJob(store.blobs)
            runner = JobRunner(store, {handler.kind: handler})
            runner.run(runner.submit(handler.kind))
        handlers = {
            "normalize": (NormalizeJob(store.blobs, batch_size=1), "normalize"),
            "triage": (TriageJob(None, batch_size=1), "triage"),
            "extract": (ExtractJob(store.blobs, current_state, batch_size=1), "attachments.extract"),
        }
        handler, stage = handlers[kind]
        runner = JobRunner(store, {handler.kind: handler})
        original, other = runner.submit(handler.kind), runner.submit(handler.kind)
        with store.batch() as conn:
            for mid in range(1, 4):
                for jid in (original, other):
                    conn.execute(
                        "INSERT INTO job_failure(job_id,stage,item_ref,error,last_at)"
                        " VALUES (?,?,?,'x','now')",
                        (jid, stage, f"mail:{mid}"),
                    )
        assert progress(store, handler, {"retry_failed": True, "retry_job_id": original}) == [2, 1, 0, 0]


def test_normalize_remaining_omits_wave_attempts_and_completed_event_cursor(tmp_path: Path) -> None:
    with closing(open_store(tmp_path)) as store:
        for mid in range(1, 5):
            add_raw(store, mid)
        handler = NormalizeJob(store.blobs, batch_size=1)
        runner = JobRunner(store, {handler.kind: handler})
        runner.run(runner.submit(handler.kind, {"wave_limit": 2}))
        values = progress(store, handler)
        assert values[0] == 1
        assert set(values[1:]) == {0}
