"""판정만 앞서 끝난 저장소도 최신 배치부터 검색 가능하게 만든다."""

from __future__ import annotations

import json
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import perf_counter

import pytest

from features.ingestion.test_waves import add_raw, factory
from mailmgr.app.assembly import MIGRATIONS, open_store
from mailmgr.app.build.api import build_status
from mailmgr.app.build.waves import pending_pipeline, pending_pipeline_count
from mailmgr.app.build.worker import BuildWorker, enqueue, resume
from mailmgr.app.config import Settings
from mailmgr.core.jobs import BatchContext, BatchResult, JobRunner
from mailmgr.core.store import Store
from mailmgr.features.ingestion.normalize import NormalizeJob
from mailmgr.features.triage.service import TriageJob, set_override


@pytest.mark.slow
def test_triaged_thousand_first_two_hundred_are_searchable_then_resume_fixed_batch(tmp_path: Path) -> None:
    settings = Settings(data_dir=tmp_path)
    with closing(open_store(tmp_path)) as store:
        for mid in range(1, 1001):
            add_raw(store, mid)
            digest = store.blobs.put(f"문서의 검토 내용 {mid}".encode())
            with store.batch() as conn:
                conn.execute(
                    "UPDATE mail SET received_at=? WHERE id=?",
                    ((datetime(2026, 1, 1, tzinfo=UTC) + timedelta(minutes=mid)).isoformat(), mid),
                )
                conn.execute(
                    "INSERT INTO attachment(mail_id,ordinal,filename,blob_hash,method)"
                    " VALUES (?,0,'검토.txt',?,'file')",
                    (mid, digest),
                )
        normal = NormalizeJob(store.blobs)
        triage = TriageJob(None)
        runner = JobRunner(store, {normal.kind: normal, triage.kind: triage})
        runner.run(runner.submit(normal.kind))
        runner.run(runner.submit(triage.kind))
        assert store.writer.execute("SELECT COUNT(*) FROM attachment_text").fetchone()[0] == 0
        assert pending_pipeline_count(store.writer) == 1000
        bid = enqueue(store, "pst_add")
        worker = BuildWorker(settings, factory)
        started = perf_counter()
        worker.run_next(store)
        first_seconds = perf_counter() - started
        status = build_status(store, bid)
        assert status["usable"] and status["searchable_mails"] == 200
        assert status["remaining_mails"] == 800 and status["waves"]["remaining"] == 4
        assert store.writer.execute("SELECT COUNT(*) FROM attachment_text").fetchone()[0] == 200
        assert len(list((tmp_path / "okf/mails").glob("*/m-*.md"))) == 200
        owners = [
            int(r[0])
            for r in store.writer.execute("SELECT owner_key FROM index_source WHERE owner_kind='mail'")
        ]
        assert sorted(owners) == list(range(801, 1001))

        class Pausing(NormalizeJob):
            def run_batch(self, ctx: BatchContext, cursor: object) -> BatchResult:
                result = super().run_batch(ctx, cursor)
                pausing.pause(bid)
                return result

        def pause_factory(s: Store, config: Settings) -> dict:
            return {**factory(s, config), normal.kind: Pausing(s.blobs)}

        pausing = BuildWorker(settings, pause_factory)
        pausing.run_next(store)
        before = build_status(store, bid)
        ids = json.loads(store.writer.execute("SELECT params FROM build WHERE id=?", (bid,)).fetchone()[0])[
            "wave_mail_ids"
        ]["2"]
        assert ids == list(range(800, 600, -1))
        add_raw(store, 1001)
        with store.batch() as conn:
            conn.execute("UPDATE mail SET received_at='2027-01-01T00:00:00Z' WHERE id=1001")
        assert build_status(store, bid)["waves"]["period"] == before["waves"]["period"]
        resume(store, bid)
        worker.run_next(store)
        same = json.loads(store.writer.execute("SELECT params FROM build WHERE id=?", (bid,)).fetchone()[0])[
            "wave_mail_ids"
        ]["2"]
        assert same == ids
        while worker.run_next(store):
            pass
        assert build_status(store, bid)["searchable_mails"] == 1001
        assert pending_pipeline_count(store.writer) == 0
        assert store.writer.execute("SELECT COUNT(*) FROM attachment_text").fetchone()[0] == 1000
        print(
            f"1000 mails already triaged: first_200={first_seconds:.3f}s "
            f"total={perf_counter() - started:.3f}s"
        )
        # 사건 경로로 한 번 더 돌아도 이미 반영한 문서는 다시 만들거나 임베딩하지 않는다.
        jobs = factory(store, settings)
        fake = jobs["search.index"].embedding
        runner = JobRunner(store, jobs)
        for kind in ("triage.classify", "attachments.extract", "ingestion.okf_render", "search.index"):
            runner.run(runner.submit(kind))
        assert fake.calls == []
        assert pending_pipeline_count(store.writer) == 0
        for mid in range(1002, 1052):
            add_raw(store, mid)
            with store.batch() as conn:
                conn.execute(
                    "UPDATE mail SET received_at=? WHERE id=?",
                    ((datetime(2027, 1, 1, tzinfo=UTC) + timedelta(minutes=mid)).isoformat(), mid),
                )
        hourly = enqueue(store, "hourly")
        started = perf_counter()
        assert worker.run_next(store)
        assert build_status(store, hourly)["state"] == "done"
        print(f"hourly_50_additions_on_1001_mails={perf_counter() - started:.3f}s")


def test_legacy_triage_cursor_skips_existing_decisions_and_exclusion_cleans_artifacts(tmp_path: Path) -> None:
    from mailmgr.core.events import unfinished_ids
    from mailmgr.features.triage.service import triage_pending

    settings = Settings(data_dir=tmp_path)
    with closing(open_store(tmp_path)) as store:
        add_raw(store, 1)
        worker = BuildWorker(settings, factory)
        enqueue(store, "initial")
        while worker.run_next(store):
            pass
        with store.batch() as conn:
            conn.execute("DELETE FROM job_mail_done WHERE stage='triage.classify'")
            conn.execute("INSERT OR REPLACE INTO event_cursor VALUES ('triage', (SELECT MAX(id) FROM event))")
        assert unfinished_ids(store.writer, triage_pending(), [1]) == []
        with store.batch() as conn:
            set_override(conn, 1, "excluded")
        assert pending_pipeline_count(store.writer) == 1
        enqueue(store, "hourly")
        while worker.run_next(store):
            pass
        assert store.writer.execute("SELECT COUNT(*) FROM index_source").fetchone()[0] == 0
        assert not list((tmp_path / "okf/mails").glob("*/m-*.md"))
        assert pending_pipeline_count(store.writer) == 0


def test_wave_counts_stay_nonnegative_when_capture_follows_cached_count(tmp_path: Path) -> None:
    with closing(open_store(tmp_path)) as store:
        bid = enqueue(store, "initial")
        with store.batch() as conn:
            conn.executemany(
                "INSERT INTO mail(id,received_at,created_at) VALUES (?,'2026-01-01','now')",
                [(mid,) for mid in range(1, 201)],
            )
            conn.execute(
                "UPDATE build SET params=json_set(params,'$.wave_mail_ids',json(?)) WHERE id=?",
                (json.dumps({"1": list(range(1, 201))}), bid),
            )
        # HTTP 응답의 공용 COUNT 직후 새 원본과 고정 배치가 커밋된 경우를 재현한다.
        waves = build_status(store, bid, pending_total=0)["waves"]
        assert (waves["current"], waves["total"], waves["remaining"]) == (1, 1, 0)


@pytest.mark.parametrize("state", ["queued", "running", "paused", "failed"])
def test_upgrade_preserves_capture_and_state_and_cancels_old_pipeline(tmp_path: Path, state: str) -> None:
    store = Store(tmp_path)
    store.migrate([m for m in MIGRATIONS if not (m.namespace == "app" and m.version == 6)])
    with store.batch() as conn:
        bid = conn.execute(
            "INSERT INTO build(kind,state,created_at) VALUES ('nightly',?,'now')", (state,)
        ).lastrowid
        capture = conn.execute(
            "INSERT INTO job(kind,state,created_at) VALUES ('app.outlook_sync','done','now')"
        ).lastrowid
        old = conn.execute(
            "INSERT INTO job(kind,state,created_at) VALUES ('attachments.extract','running','now')"
        ).lastrowid
        conn.execute(
            "INSERT INTO build_step(build_id,seq,kind,params,job_id) VALUES (?,0,'app.outlook_sync','{}',?)",
            (bid, capture),
        )
        conn.execute(
            "INSERT INTO build_step(build_id,seq,kind,params,job_id)"
            " VALUES (?,1,'attachments.extract','{}',?)",
            (bid, old),
        )
    store.close()
    with closing(open_store(tmp_path)) as store:
        status = build_status(store, bid)
        assert status["state"] == state
        assert status["steps"][0]["job_id"] == capture
        assert [s["kind"] for s in status["steps"]][1:] == [
            "ingestion.normalize",
            "triage.classify",
            "attachments.extract",
            "attachments.office",
            "ingestion.okf_render",
            "search.index",
        ]
        cancelled = store.writer.execute("SELECT state,params,error FROM job WHERE id=?", (old,)).fetchone()
        assert cancelled[0] == "failed" and json.loads(cancelled[1])["cancelled"]
        assert "취소" in cancelled[2]
        assert (
            json.loads(store.writer.execute("SELECT params FROM build WHERE id=?", (bid,)).fetchone()[0])[
                "wave_size"
            ]
            == 200
        )
    with closing(open_store(tmp_path)) as store:
        assert (
            store.writer.execute("SELECT COUNT(*) FROM build_step WHERE build_id=?", (bid,)).fetchone()[0]
            == 7
        )


@pytest.mark.parametrize("legacy", [False, True])
def test_new_waves_use_current_pipeline_including_lineage(tmp_path: Path, legacy: bool) -> None:
    from mailmgr.app.build.worker import WAVE_PIPELINE

    with closing(open_store(tmp_path)) as store:
        for mid in (1, 2):
            add_raw(store, mid)
        bid = enqueue(store, "pst_add")
        conn = store.writer
        first = [
            r[0]
            for r in conn.execute(
                "SELECT kind FROM build_step WHERE build_id=? AND json_extract(params,'$.wave')=1"
                " ORDER BY seq",
                (bid,),
            )
        ]
        assert first == list(WAVE_PIPELINE)
        assert first.index("attachments.lineage") == first.index("attachments.office") + 1
        if legacy:
            # 마이그레이션 6이 만든 진행 중 빌드에는 이 단계가 아직 없다.
            with store.batch() as writer:
                writer.execute(
                    "DELETE FROM build_step WHERE build_id=? AND kind='attachments.lineage'", (bid,)
                )
        assert BuildWorker._next_wave(store, bid)
        second = [
            r[0]
            for r in conn.execute(
                "SELECT kind FROM build_step WHERE build_id=? AND json_extract(params,'$.wave')=2"
                " ORDER BY seq",
                (bid,),
            )
        ]
        assert second == list(WAVE_PIPELINE)
        assert second.index("attachments.lineage") == second.index("attachments.office") + 1


def test_waves_skip_mails_before_start_date(tmp_path: Path) -> None:
    """가져오기 시작일: 기간 밖 메일은 물결 대상·남은 수에서 빠진다(초기 구축 설계 "가져오기 시작일")."""
    store = open_store(tmp_path)
    try:
        for mid in range(1, 11):
            add_raw(store, mid)  # 받은 시각 2026-01-01 ~ 2026-01-10
        cutoff = "2026-01-06T00:00:00Z"
        assert pending_pipeline(store.writer, 100, cutoff) == [10, 9, 8, 7, 6]
        assert pending_pipeline_count(store.writer, cutoff=cutoff) == 5
        assert pending_pipeline_count(store.writer, [1, 2, 7], cutoff=cutoff) == 1
        assert pending_pipeline_count(store.writer) == 10
    finally:
        store.close()
