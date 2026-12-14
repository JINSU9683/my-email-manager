from __future__ import annotations

import json
import os
from pathlib import Path
from time import perf_counter
from typing import Any

import pytest

from mailmgr.app.assembly import MIGRATIONS, open_store, pin_embedding
from mailmgr.app.build.api import build_status
from mailmgr.app.build.worker import BuildWorker, enqueue, resume
from mailmgr.app.config import Settings
from mailmgr.core.embedding import LocalEmbedding
from mailmgr.core.events import MAIL_CAPTURED, advance, publish
from mailmgr.core.jobs import BatchContext, BatchResult, GpuLease, JobRunner
from mailmgr.core.store import Store
from mailmgr.features.attachments.adapters.office_com import ComOfficeReader
from mailmgr.features.attachments.lineage import LineageJob
from mailmgr.features.attachments.office import OfficeJob
from mailmgr.features.attachments.service import ExtractJob
from mailmgr.features.ingestion.domain.props import PR_BODY, PR_TRANSPORT_HEADERS, MessageBag, Prop
from mailmgr.features.ingestion.normalize import NormalizeJob
from mailmgr.features.ingestion.okf import OkfRenderJob
from mailmgr.features.ingestion.pst_job import PST_CAPTURE, PstCaptureJob, register_pst
from mailmgr.features.search.service import IndexJob
from mailmgr.features.triage.service import TriageJob, current_state

from ..search.conftest import FakeEmbedding


def add_raw(
    store: Store, mid: int, body: str | None = None, *, automatic: bool = False, conn: object = None
) -> None:
    data = MessageBag(
        {
            PR_BODY: Prop(
                0x001F,
                (body or f"검토 결과와 일정 예산을 공유합니다. 상세 검토 의견을 보내 주세요 {mid}").encode(
                    "utf-16-le"
                ),
            )
        }
    ).to_bytes()
    if automatic:
        bag = MessageBag.from_bytes(data)
        bag.props[PR_TRANSPORT_HEADERS] = Prop(0x001F, "Auto-Submitted: auto-generated".encode("utf-16-le"))
        data = bag.to_bytes()
    blob = store.blobs.put(data)
    if conn is not None:
        _insert_raw(conn, blob, data, mid)
        return
    with store.batch() as batch:
        _insert_raw(batch, blob, data, mid)


def _insert_raw(conn: Any, blob: str, data: bytes, mid: int) -> None:
    raw = conn.execute(
        "INSERT INTO raw_object(blob_hash,format,size,captured_at) VALUES (?,'pst_props',?,'2026-01-01')",
        (blob, len(data)),
    ).lastrowid
    conn.execute(
        "INSERT INTO mail(id,canonical_raw_id,subject,sender_address,received_at,created_at)"
        " VALUES (?,?,?,'sender@example.test',?,'2026-01-01')"
        " ON CONFLICT(id) DO UPDATE SET canonical_raw_id=excluded.canonical_raw_id",
        (mid, raw, f"검토 {mid}", f"2026-01-{mid:02}T00:00:00Z"),
    )
    publish(conn, MAIL_CAPTURED, {"mail_id": mid})


class NoInterpretation:
    kind = "interpretation.recent"

    def run_batch(self, ctx: BatchContext, cursor: object) -> BatchResult:
        return BatchResult(None, 0, True)


class NoSignatures(NoInterpretation):
    kind = "interpretation.signatures"


class NoPersonCards(NoInterpretation):
    kind = "interpretation.person_cards"


def factory(store: Store, settings: Settings) -> dict:
    fake = FakeEmbedding()
    return {
        "ingestion.normalize": NormalizeJob(store.blobs, batch_size=2),
        "triage.classify": TriageJob(None),
        "attachments.extract": ExtractJob(store.blobs, current_state),
        "attachments.office": OfficeJob(
            store.blobs, current_state, ComOfficeReader(), settings.data_dir, lambda _: False
        ),
        "attachments.lineage": LineageJob(current_state),
        "ingestion.okf_render": OkfRenderJob(settings.data_dir / "okf", current_state),
        "search.index": IndexJob(
            fake, current_state, pin_embedding, GpuLease({"embedding": fake.unload}), tokenize=lambda x: x
        ),
        "interpretation.recent": NoInterpretation(),
        "interpretation.signatures": NoSignatures(),
        "interpretation.person_cards": NoPersonCards(),
    }


@pytest.mark.parametrize("kind", ["pst_add"])
def test_recent_wave_is_usable_then_pause_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    from mailmgr.app.build import worker as module

    monkeypatch.setitem(module.WAVE_SIZES, kind, 3)
    settings = Settings(data_dir=tmp_path)
    store = open_store(tmp_path)
    for mid in range(1, 10):
        add_raw(store, mid)
    with store.batch() as conn:
        conn.execute("UPDATE mail SET sent_at=received_at,received_at=NULL WHERE id=9")
        conn.execute("UPDATE mail SET received_at='2026-01-08T00:00:00Z' WHERE id=7")
    bid = enqueue(store, kind)
    worker = BuildWorker(settings, factory)
    worker.run_next(store)
    status = build_status(store, bid)
    assert status["usable"] is True
    assert status["state"] == "running"
    assert status["searchable_mails"] == 3
    assert status["remaining_mails"] == 6
    assert status["stage_totals"]["ingestion.normalize"] == 3
    assert (
        next(step for step in status["steps"] if step["kind"] == "search.index")["result"]["usable"] is True
    )
    selected = store.writer.execute(
        "SELECT c.cursor FROM job_checkpoint c JOIN job j ON j.id=c.job_id WHERE j.kind='ingestion.normalize'"
    ).fetchone()[0]
    assert json.loads(selected)["mail_ids"] == [9, 8, 7]
    assert [r[0] for r in store.writer.execute("SELECT mail_id FROM mail_body ORDER BY mail_id")] == [7, 8, 9]
    assert {
        r[0] for r in store.writer.execute("SELECT owner_key FROM index_source WHERE owner_kind='mail'")
    } == {"7", "8", "9"}
    worker.pause(bid)
    worker.run_next(store)
    assert build_status(store, bid)["state"] == "paused"
    store.close()
    store = open_store(tmp_path)
    worker = BuildWorker(settings, factory)
    assert not worker.run_next(store)
    resume(store, bid)
    while worker.run_next(store):
        pass
    assert build_status(store, bid)["state"] == "done"
    assert store.writer.execute("SELECT COUNT(*) FROM mail_body").fetchone()[0] == 9
    assert (
        store.writer.execute(
            "SELECT SUM(progress_done) FROM job WHERE kind='ingestion.normalize'"
        ).fetchone()[0]
        == 9
    )
    store.close()


def test_migration_preserves_consumed_captures_and_new_revision(tmp_path: Path) -> None:
    from mailmgr.features.ingestion.normalize import pending_wave
    from mailmgr.features.ingestion.schema import INGESTION_MIGRATIONS

    store = Store(tmp_path)
    store.migrate([m for m in MIGRATIONS if not (m.namespace == "ingestion" and m.version == 5)])
    add_raw(store, 1)
    with store.batch() as conn:
        eid = conn.execute("SELECT MAX(id) FROM event").fetchone()[0]
        advance(conn, "ingestion.normalize", eid)
    add_raw(store, 2)
    store.migrate(INGESTION_MIGRATIONS)
    assert pending_wave(store.writer, 10) == [2]
    add_raw(store, 1, "원본이 변경되었습니다.")
    assert pending_wave(store.writer, 10) == [2, 1]
    store.close()


def test_wave_then_event_does_not_repeat_but_changed_raw_does(tmp_path: Path) -> None:
    store = open_store(tmp_path)
    add_raw(store, 1)
    runner = JobRunner(store, {"ingestion.normalize": NormalizeJob(store.blobs)})
    runner.run(runner.submit("ingestion.normalize", {"wave_limit": 3}))
    count = store.writer.execute("SELECT COUNT(*) FROM event WHERE type='mail.normalized'").fetchone()[0]
    runner.run(runner.submit("ingestion.normalize"))
    assert (
        store.writer.execute("SELECT COUNT(*) FROM event WHERE type='mail.normalized'").fetchone()[0] == count
    )
    add_raw(store, 1, "바뀐 원본의 새 본문입니다. 일정 검토 내용을 수정했습니다.")
    runner.run(runner.submit("ingestion.normalize"))
    assert store.writer.execute("SELECT new_body_md FROM mail_body").fetchone()[0].startswith("바뀐 원본")
    assert (
        store.writer.execute("SELECT COUNT(*) FROM event WHERE type='mail.normalized'").fetchone()[0] > count
    )
    store.close()


def test_restart_mid_wave_keeps_selected_ids_and_checkpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mailmgr.app.build import worker as module

    monkeypatch.setitem(module.WAVE_SIZES, "pst_add", 3)
    settings = Settings(data_dir=tmp_path)
    store = open_store(tmp_path)
    for mid in range(1, 7):
        add_raw(store, mid)
    bid = enqueue(store, "pst_add")

    class StopAfterBatch(NormalizeJob):
        def run_batch(self, ctx: BatchContext, cursor: object) -> BatchResult:
            result = super().run_batch(ctx, cursor)
            worker._stop.set()
            return result

    def interrupted(s: Store, config: Settings) -> dict:
        return {**factory(s, config), "ingestion.normalize": StopAfterBatch(s.blobs, batch_size=2)}

    worker = BuildWorker(settings, interrupted)
    worker.run_next(store)
    assert build_status(store, bid)["state"] == "running"
    assert not build_status(store, bid)["usable"]
    assert [r[0] for r in store.writer.execute("SELECT mail_id FROM mail_body ORDER BY mail_id")] == [5, 6]
    store.close()
    store = open_store(tmp_path)
    restarted = BuildWorker(settings, factory)
    restarted.run_next(store)
    assert build_status(store, bid)["usable"]
    assert [r[0] for r in store.writer.execute("SELECT mail_id FROM mail_body ORDER BY mail_id")] == [4, 5, 6]
    while restarted.run_next(store):
        pass
    assert (
        store.writer.execute(
            "SELECT SUM(progress_done) FROM job WHERE kind='ingestion.normalize'"
        ).fetchone()[0]
        == 6
    )
    store.close()


@pytest.mark.parametrize(
    "kind,size", [("initial", 200), ("pst_add", 200), ("hourly", 50), ("nightly", 200), ("sync", 200)]
)
def test_build_kind_selects_wave_size(tmp_path: Path, kind: str, size: int) -> None:
    store = open_store(tmp_path)
    try:
        bid = enqueue(store, kind)
        params = json.loads(
            store.writer.execute(
                "SELECT params FROM build_step WHERE build_id=? AND kind='ingestion.normalize'", (bid,)
            ).fetchone()[0]
        )
        assert params == {"wave": 1, "wave_limit": size}
    finally:
        store.close()


@pytest.mark.parametrize("kind", ["pst_add", "hourly", "nightly", "sync"])
@pytest.mark.parametrize("shutdown", [False, True])
def test_all_waves_resume_fixed_ids_after_new_mail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, shutdown: bool
) -> None:
    from mailmgr.app.build import worker as module

    monkeypatch.setitem(module.WAVE_SIZES, kind, 3)
    settings = Settings(data_dir=tmp_path)
    store = open_store(tmp_path)
    for mid in range(1, 6):
        add_raw(store, mid)
    bid = enqueue(store, kind)

    class Pausing(NormalizeJob):
        def run_batch(self, ctx: BatchContext, cursor: object) -> BatchResult:
            result = super().run_batch(ctx, cursor)
            if shutdown:
                worker._stop.set()
            else:
                worker.pause(bid)
            return result

    def paused(s: Store, config: Settings) -> dict:
        return {**factory(s, config), "ingestion.normalize": Pausing(s.blobs, batch_size=2)}

    worker = BuildWorker(settings, paused)
    worker.run_next(store)
    before = build_status(store, bid)
    assert before["waves"] == {
        "current": 1,
        "total": 2,
        "remaining": 1,
        "size": 3,
        "period": {"from": "2026-01-03", "to": "2026-01-05"},
    }
    job_id = store.writer.execute(
        "SELECT job_id FROM build_step WHERE build_id=? AND kind='ingestion.normalize'", (bid,)
    ).fetchone()[0]

    def checkpoint() -> dict:
        return json.loads(
            store.writer.execute("SELECT cursor FROM job_checkpoint WHERE job_id=?", (job_id,)).fetchone()[0]
        )

    assert checkpoint()["mail_ids"] == [5, 4, 3]
    add_raw(store, 6)
    assert build_status(store, bid)["waves"]["period"] == before["waves"]["period"]
    store.close()
    store = open_store(tmp_path)
    worker = BuildWorker(settings, factory)
    if not shutdown:
        assert not worker.run_next(store)
        resume(store, bid)
    worker.run_next(store)
    assert checkpoint()["mail_ids"] == [5, 4, 3]
    assert checkpoint()["after"] == 3
    assert [r[0] for r in store.writer.execute("SELECT mail_id FROM mail_body ORDER BY mail_id")] == [3, 4, 5]
    while worker.run_next(store):
        pass
    status = build_status(store, bid)
    assert status["state"] == "done"
    assert status["usable"] is (kind in {"initial", "pst_add"})
    assert status["waves"] == {"current": 2, "total": 2, "remaining": 0, "size": 3, "period": None}
    jobs = store.writer.execute(
        "SELECT c.cursor FROM build_step s JOIN job_checkpoint c ON c.job_id=s.job_id"
        " WHERE s.build_id=? AND s.kind='ingestion.normalize' ORDER BY s.seq",
        (bid,),
    ).fetchall()
    assert [json.loads(row[0])["mail_ids"] for row in jobs] == [[5, 4, 3], [6, 2, 1]]
    names = [r[0] for r in store.writer.execute("SELECT kind FROM build_step WHERE build_id=?", (bid,))]
    assert names.count("interpretation.recent") == (0 if kind == "hourly" else 1)
    assert names.count("interpretation.signatures") == (0 if kind == "hourly" else 1)
    assert names.count("search.index") == (2 if kind == "hourly" else 3)
    store.close()


def test_failed_wave_item_is_isolated_and_can_retry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from mailmgr.app.build import worker as module
    from mailmgr.features.ingestion.normalize import Normalizer

    monkeypatch.setitem(module.WAVE_SIZES, "pst_add", 3)
    settings = Settings(data_dir=tmp_path)
    store = open_store(tmp_path)
    for mid in range(1, 6):
        add_raw(store, mid)
    original = Normalizer.normalize

    def fail_one(self: Normalizer, mid: int) -> None:
        if mid == 4:
            raise ValueError("시험 손상 원본")
        original(self, mid)

    monkeypatch.setattr(Normalizer, "normalize", fail_one)
    bid = enqueue(store, "pst_add")
    worker = BuildWorker(settings, factory)
    while worker.run_next(store):
        pass
    assert build_status(store, bid)["state"] == "done"
    assert store.writer.execute("SELECT COUNT(*) FROM mail_body").fetchone()[0] == 4
    assert store.writer.execute("SELECT COUNT(*) FROM job_failure WHERE resolved=0").fetchone()[0] == 1
    monkeypatch.setattr(Normalizer, "normalize", original)
    enqueue(
        store,
        "retry",
        steps=[
            ("ingestion.normalize", {"retry_failed": True, "wave_limit": 3}),
            ("triage.classify", {}),
            ("attachments.extract", {}),
            ("ingestion.okf_render", {}),
            ("search.index", {}),
        ],
    )
    worker.run_next(store)
    assert store.writer.execute("SELECT COUNT(*) FROM mail_body").fetchone()[0] == 5
    assert store.writer.execute("SELECT COUNT(*) FROM job_failure WHERE resolved=0").fetchone()[0] == 0
    store.close()


def snapshot(store: Store) -> dict:
    conn = store.writer
    keys = {
        r["id"]: (r["internet_message_id"] or r["restored_key"] or str(r["id"]))
        for r in conn.execute("SELECT * FROM mail")
    }

    threads = {
        r[0]: tuple(
            sorted(
                keys[x[0]]
                for x in conn.execute("SELECT mail_id FROM thread_member WHERE thread_id=?", (r[0],))
            )
        )
        for r in conn.execute("SELECT id FROM thread")
    }
    return {
        "bodies": sorted(
            (keys[r[0]], *r[1:])
            for r in conn.execute(
                "SELECT mail_id,body_source,new_body_md,signature_md,normalizer_version FROM mail_body"
            )
        ),
        "blocks": sorted(
            (keys[r[0]], *r[1:4], keys.get(r[4], ""), r[5] or "")
            for r in conn.execute(
                "SELECT mail_id,seq,kind,text_md,quoted_mail_id,quote_header FROM body_block"
            )
        ),
        "members": sorted(
            (keys[r[0]], threads[r[1]], keys.get(r[2], ""), *r[3:])
            for r in conn.execute(
                "SELECT mail_id,thread_id,parent_mail_id,link_basis,depth FROM thread_member"
            )
        ),
        "status": sorted(
            (keys[r[0]], str(current_state(conn, r[0]))) for r in conn.execute("SELECT id FROM mail")
        ),
        "index": sorted(
            (r[0], keys.get(int(r[1]), r[1]) if r[0] == "mail" else r[1], r[2])
            for r in conn.execute("SELECT owner_kind,owner_key,triage_state FROM index_source")
        ),
    }


@pytest.mark.parametrize("automatic", [False, True])
def test_old_wave_promotes_recent_mail_only_after_human_reply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, automatic: bool
) -> None:
    from mailmgr.app.build import worker as module

    monkeypatch.setitem(module.WAVE_SIZES, "pst_add", 1)
    settings = Settings(data_dir=tmp_path)
    store = open_store(tmp_path)
    add_raw(store, 2)
    add_raw(store, 1, automatic=automatic)
    with store.batch() as conn:
        conn.execute("UPDATE mail SET internet_message_id='<latest>' WHERE id=2")
        conn.execute("UPDATE mail SET in_reply_to='<latest>' WHERE id=1")

    def classify(*_: object) -> tuple[str, None]:
        return json.dumps({"state": "record_only", "confidence": 0.9, "reason": "시험"}), None

    def configured(s: Store, config: Settings) -> dict:
        return {**factory(s, config), "triage.classify": TriageJob(classify)}

    enqueue(store, "pst_add")
    worker = BuildWorker(settings, configured)
    worker.run_next(store)
    assert current_state(store.writer, 2) == "record_only"
    while worker.run_next(store):
        pass
    assert current_state(store.writer, 2) == ("record_only" if automatic else "indexed")
    assert store.writer.execute(
        "SELECT triage_state FROM index_source WHERE owner_kind='mail' AND owner_key='2'"
    ).fetchone()[0] == current_state(store.writer, 2)
    store.close()


@pytest.mark.slow
@pytest.mark.parametrize(
    "embedding",
    [
        "fake",
        pytest.param(
            "kure",
            marks=pytest.mark.skipif(
                os.environ.get("MAILMGR_TEST_EMBED") != "1", reason="실제 KURE 선택 시험"
            ),
        ),
    ],
)
def test_sample_waves_equal_serial_and_measure(
    sample_pst: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, embedding: str
) -> None:
    from mailmgr.app.build.worker import PIPELINE

    results = []
    timings = {}
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    monkeypatch.setenv("HF_HUB_DISABLE_TELEMETRY", "1")
    if embedding == "kure":
        from huggingface_hub import constants

        monkeypatch.setattr(constants, "HF_HUB_OFFLINE", True)
        # 두 경로 모두 라이브러리·CUDA 초기화는 마치고, 모델은 내린 같은 상태에서 시작한다.
        warmup = LocalEmbedding()
        warmup.count_tokens("합성 성능 시험")
        warmup.encode_documents(["합성 성능 시험의 초기화 문장입니다."])
        warmup.unload()
    for mode in ("serial", "waves"):
        settings = Settings(data_dir=tmp_path / mode)
        store = open_store(settings.data_dir)
        with store.batch() as conn:
            sid = register_pst(conn, sample_pst)

        def sample_factory(s: Store, config: Settings) -> dict:
            jobs = {**factory(s, config), PST_CAPTURE: PstCaptureJob(s.blobs)}
            if embedding == "kure":
                model = LocalEmbedding()
                jobs["search.index"] = IndexJob(
                    model,
                    current_state,
                    pin_embedding,
                    GpuLease({"embedding": model.unload}),
                    tokenize=lambda x: x,
                )
            return jobs

        steps = [(PST_CAPTURE, {"source_id": sid}), *((name, {}) for name in PIPELINE)]
        bid = enqueue(store, "pst_add", steps=steps if mode == "serial" else None)
        worker = BuildWorker(settings, sample_factory)
        started = perf_counter()
        worker.run_next(store)
        if mode == "waves":
            timings["first_200_seconds"] = round(perf_counter() - started, 3)
            status = build_status(store, bid)
            assert status["usable"]
            expected = {
                r[0]
                for r in store.writer.execute(
                    "SELECT id FROM mail WHERE is_restored=0"
                    " ORDER BY COALESCE(received_at,sent_at) DESC,id DESC LIMIT 200"
                )
            }
            actual = {
                r[0]
                for r in store.writer.execute(
                    "SELECT mail_id FROM mail_body JOIN mail ON mail.id=mail_body.mail_id WHERE is_restored=0"
                )
            }
            assert actual == expected
        while worker.run_next(store):
            pass
        assert build_status(store, bid)["state"] == "done"
        assert store.writer.execute("SELECT COUNT(*) FROM job_failure WHERE resolved=0").fetchone()[0] == 0
        timings[f"{mode}_total_seconds"] = round(perf_counter() - started, 3)
        results.append(snapshot(store))
        store.close()
    print(f"wave timings ({embedding} embedding, no interpretation): {timings}")
    for key in results[0]:
        assert results[0][key] == results[1][key], key


def test_initial_build_finishes_after_first_wave_and_next_run_continues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """초기 적재는 첫 배치만 하고 완료한다. 남은 메일은 다음 정기 실행이 이어 처리한다."""
    from mailmgr.app.build import worker as module

    monkeypatch.setitem(module.WAVE_SIZES, "initial", 3)
    monkeypatch.setitem(module.WAVE_SIZES, "hourly", 3)
    settings = Settings(data_dir=tmp_path)
    store = open_store(tmp_path)
    for mid in range(1, 10):
        add_raw(store, mid)
    bid = enqueue(store, "initial")
    worker = BuildWorker(settings, factory)
    while worker.run_next(store):
        pass
    status = build_status(store, bid)
    assert status["state"] == "done"
    assert status["usable"] is True
    assert status["searchable_mails"] == 3
    assert status["remaining_mails"] == 6
    assert status["waves"] == {"current": 1, "total": 1, "remaining": 0, "size": 3, "period": None}
    assert [r[0] for r in store.writer.execute("SELECT mail_id FROM mail_body ORDER BY mail_id")] == [7, 8, 9]

    nid = enqueue(store, "hourly")
    while worker.run_next(store):
        pass
    assert build_status(store, nid)["state"] == "done"
    assert store.writer.execute("SELECT COUNT(*) FROM mail_body").fetchone()[0] == 9
    assert build_status(store, nid)["remaining_mails"] == 0
    store.close()


def test_initial_build_also_handles_mail_created_during_first_wave_when_it_fits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """첫 배치 한도 안이면 적재 중 새로 생긴 메일(인용 복원 메일 등)도 같은 초기 적재에서 처리한다."""
    from mailmgr.app.build import worker as module

    monkeypatch.setitem(module.WAVE_SIZES, "initial", 5)
    settings = Settings(data_dir=tmp_path)
    store = open_store(tmp_path)
    for mid in range(1, 4):
        add_raw(store, mid)
    jobs = factory(store, settings)
    normalize = jobs["ingestion.normalize"]

    class AddsMailOnce:
        kind = "ingestion.normalize"
        added = False

        def run_batch(self, ctx: BatchContext, cursor: object) -> BatchResult:
            result = normalize.run_batch(ctx, cursor)
            if result.done and not AddsMailOnce.added:
                AddsMailOnce.added = True
                add_raw(store, 4, conn=ctx.conn)  # 정규화가 새로 만든 메일 흉내
            return result

    jobs["ingestion.normalize"] = AddsMailOnce()
    bid = enqueue(store, "initial")
    worker = BuildWorker(settings, lambda *_: jobs)
    while worker.run_next(store):
        pass
    status = build_status(store, bid)
    assert status["state"] == "done"
    assert status["remaining_mails"] == 0
    assert status["searchable_mails"] == 4
    assert status["waves"]["current"] == status["waves"]["total"] == 2
    store.close()


def test_initial_build_reports_single_wave_while_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mailmgr.app.build import worker as module

    monkeypatch.setitem(module.WAVE_SIZES, "initial", 3)
    store = open_store(tmp_path)
    try:
        for mid in range(1, 10):
            add_raw(store, mid)
        bid = enqueue(store, "initial")
        waves = build_status(store, bid)["waves"]
        assert (waves["current"], waves["total"], waves["remaining"]) == (1, 1, 0)
    finally:
        store.close()
