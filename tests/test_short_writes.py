"""적재가 쓰기 잠금을 오래 잡지 않는다(초기 구축 설계 "쓰기 잠금 공정성", 2026-12-12).

전체를 훑는 조회와 파일 일은 쓰기 트랜잭션 밖에서 하고, 그 사이 요청 쪽이 바꾼 것은 놓치지 않는다.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from time import perf_counter
from typing import Any

import pytest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel

from mailmgr.app import assembly
from mailmgr.app.assembly import open_store
from mailmgr.app.build import worker as worker_module
from mailmgr.app.build.worker import BuildWorker, enqueue
from mailmgr.app.config import Settings
from mailmgr.core.events import MAIL_NORMALIZED, MAIL_TRIAGED, publish
from mailmgr.core.jobs import BatchContext, BatchResult, JobRunner, JobState
from mailmgr.core.llm import (
    Endpoint,
    EndpointKind,
    LlmGateway,
    MemoryCredentialStore,
    load_stage,
    save_endpoint,
    save_stage,
)
from mailmgr.core.store import Store
from mailmgr.features.ingestion import merge, normalize
from mailmgr.features.ingestion import okf as okf_module
from mailmgr.features.ingestion.normalize import NORMALIZE, NormalizeJob
from mailmgr.features.ingestion.okf import OKF_RENDER, OkfRenderJob, OkfWriter, rendering_pending
from mailmgr.features.interpretation import okf as ai_okf
from mailmgr.features.interpretation import recent
from mailmgr.features.interpretation.okf import InterpretationWriter, ThreadCardWriter
from mailmgr.features.interpretation.recent import RECENT, RecentJob
from mailmgr.features.interpretation.service import VISION_STAGE
from mailmgr.features.triage.service import LLM_STAGE as TRIAGE_STAGE
from mailmgr.features.triage.service import TRIAGE


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    value = open_store(tmp_path)
    yield value
    value.close()


def add_mail(conn: sqlite3.Connection, mid: int, subject: str = "확인") -> None:
    conn.execute(
        "INSERT INTO mail(id,subject,sent_at,created_at)"
        " VALUES (?,?,'2026-01-05T00:00:00Z','2026-01-05T00:00:00Z')",
        (mid, subject),
    )
    conn.execute(
        "INSERT INTO mail_body(mail_id,body_source,new_body_md,normalizer_version)"
        " VALUES (?,'plain','확인했습니다.',?)",
        (mid, normalize.NORMALIZER_VERSION),
    )
    conn.execute("INSERT INTO thread(id,title,last_at) VALUES (?,?,'2026-01-05T00:00:00Z')", (mid, subject))
    conn.execute("INSERT INTO thread_member VALUES (?,?,NULL,'root',0)", (mid, mid))
    publish(conn, MAIL_NORMALIZED, {"mail_id": mid})


class NoopJob:
    def run_batch(self, ctx: BatchContext, cursor: Any) -> BatchResult:
        return BatchResult(None, 0, True, 0)


def outside_only(
    monkeypatch: pytest.MonkeyPatch, store: Store, owner: Any, name: str, calls: list[str]
) -> None:
    """이 함수가 쓰기 트랜잭션 안에서 불리면 실패한다."""
    original: Callable[..., Any] = getattr(owner, name)

    def checked(*args: Any, **kwargs: Any) -> Any:
        assert not store.writer.in_transaction, f"{name}을(를) 쓰기 트랜잭션 안에서 불렀다"
        calls.append(name)
        return original(*args, **kwargs)

    monkeypatch.setattr(owner, name, checked)


def run(store: Store, handler: Any, params: dict[str, Any] | None = None) -> None:
    runner = JobRunner(store, {handler.kind: handler})
    jid = runner.submit(handler.kind, params)
    assert runner.run(jid) == JobState.DONE, runner._load(jid)["error"]


def events(store: Store, kind: str) -> list[dict[str, Any]]:
    return [
        json.loads(row[0])
        for row in store.writer.execute("SELECT payload FROM event WHERE type=? ORDER BY id", (kind,))
    ]


# --- 실행기 ---------------------------------------------------------------------------------------


def test_closing_batch_is_committed_but_not_counted(store: Store) -> None:
    class Closing:
        kind = "closing"

        def __init__(self) -> None:
            self.steps: list[tuple[str, Any, bool]] = []

        def prepare_batch(self, ctx: BatchContext, cursor: Any | None) -> None:
            self.steps.append(("prepare", cursor, store.writer.in_transaction))

        def run_batch(self, ctx: BatchContext, cursor: Any | None) -> BatchResult:
            self.steps.append(("run", cursor, store.writer.in_transaction))
            if cursor is None:
                return BatchResult("items", 1, False, remaining=0, closing=True)
            return BatchResult(cursor, 0, True, remaining=0)

    handler = Closing()
    runner = JobRunner(store, {"closing": handler})
    assert runner.run(runner.submit("closing"), max_batches=1) == JobState.DONE
    assert handler.steps == [
        ("prepare", None, False),
        ("run", None, True),
        ("prepare", "items", False),
        ("run", "items", True),
    ]


# --- 메일 Markdown --------------------------------------------------------------------------------


@pytest.mark.parametrize("scoped", [True, False], ids=["wave", "events"])
def test_okf_writes_files_outside_the_write_transaction(
    store: Store, monkeypatch: pytest.MonkeyPatch, scoped: bool
) -> None:
    with store.batch() as conn:
        for mid in (1, 2, 3):
            add_mail(conn, mid)
    calls: list[str] = []
    outside_only(monkeypatch, store, okf_module, "_write", calls)
    outside_only(monkeypatch, store, OkfWriter, "_prune_files", calls)
    root = store.data_dir / "okf"
    run(store, OkfRenderJob(root, batch_size=1), {"mail_ids": [1, 2, 3]} if scoped else None)
    assert calls.count("_prune_files") == 1
    assert len(list(root.glob("mails/2026-01/m-*.md"))) == 3
    assert (root / "index.md").is_file()
    done = store.writer.execute("SELECT COUNT(*) FROM job_mail_done WHERE stage=?", (OKF_RENDER,))
    assert done.fetchone()[0] == 3


def change_while_rendering(store: Store, monkeypatch: pytest.MonkeyPatch, target: int) -> None:
    """target을 처음 렌더한 직후(저장 전) 화면이 그 메일을 바꾼 상황을 만든다."""
    original, changed = OkfWriter._mail_doc, []

    def document(writer: OkfWriter, mid: int, rel: str, written: set[Path]) -> str:
        text = original(writer, mid, rel, written)
        if mid == target and not changed:
            changed.append(mid)
            with store.batch() as other:
                other.execute("UPDATE mail SET subject='바뀐 제목' WHERE id=?", (target,))
                publish(other, MAIL_TRIAGED, {"mail_id": target})
        return text

    monkeypatch.setattr(OkfWriter, "_mail_doc", document)


# 물결은 최신 메일(2)부터, 이벤트 경로는 사건 순서(1)부터 렌더한다.
@pytest.mark.parametrize(("scoped", "target"), [(True, 2), (False, 1)], ids=["wave", "events"])
def test_okf_change_after_rendering_is_rendered_again(
    store: Store, monkeypatch: pytest.MonkeyPatch, scoped: bool, target: int
) -> None:
    """렌더와 저장 사이에 화면이 바꾼 메일은 완료로 표시하지 않고 같은 작업에서 다시 렌더한다."""
    with store.batch() as conn:
        for mid in (1, 2):
            add_mail(conn, mid, "처음 제목")
    change_while_rendering(store, monkeypatch, target)
    root = store.data_dir / "okf"
    run(store, OkfRenderJob(root, batch_size=1), {"mail_ids": [1, 2]} if scoped else None)
    assert "바뀐 제목" in (root / f"mails/2026-01/m-{target:06d}.md").read_text("utf-8")
    assert "바뀐 제목" in (root / "mails/2026-01/index.md").read_text("utf-8")
    predicate, args = rendering_pending()
    assert not store.writer.execute("SELECT 1 FROM mail m WHERE " + predicate, args).fetchall()  # noqa: S608


def test_okf_change_during_the_last_wave_batch_stays_unfinished_for_the_next_job(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    with store.batch() as conn:
        for mid in (1, 2):
            add_mail(conn, mid, "처음 제목")
    change_while_rendering(store, monkeypatch, 1)
    root = store.data_dir / "okf"
    run(store, OkfRenderJob(root, batch_size=1), {"mail_ids": [1, 2]})
    predicate, args = rendering_pending()
    left = store.writer.execute("SELECT m.id FROM mail m WHERE " + predicate, args).fetchall()  # noqa: S608
    assert [row[0] for row in left] == [1]
    run(store, OkfRenderJob(root, batch_size=1), {"mail_ids": [1, 2]})
    assert "바뀐 제목" in (root / "mails/2026-01/m-000001.md").read_text("utf-8")


# --- 정규화 ---------------------------------------------------------------------------------------


def test_merge_evidence_is_found_outside_and_redone_when_the_input_changed(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    with store.batch() as conn:
        for mid in (1, 2):
            add_mail(conn, mid)
    found: list[str] = []
    outside_only(monkeypatch, store, merge, "_read_threads", found)
    original = normalize.find_evidence
    stamps: list[int] = []

    def evidence(conn: sqlite3.Connection) -> merge.MergeEvidence:
        value = original(conn)
        stamps.append(value.stamp)
        if len(stamps) == 1:  # 근거를 찾는 사이 화면에서 합치기를 되돌린 상황
            with store.batch() as other:
                publish(other, MAIL_NORMALIZED, {"mail_id": 1})
        return value

    monkeypatch.setattr(normalize, "find_evidence", evidence)
    run(store, NormalizeJob(store.blobs, batch_size=1))
    assert len(found) == len(stamps) == 2
    assert stamps[1] > stamps[0]
    assert store.writer.execute("SELECT COUNT(*) FROM thread_origin").fetchone()[0] == 2


def test_merge_evidence_stamp_ignores_unrelated_decisions(store: Store) -> None:
    """판단함 응답이 이어져도 합치기 근거를 다시 찾느라 작업이 끝나지 않는 일이 없다."""
    with store.batch() as conn:
        add_mail(conn, 1)
        before = merge.evidence_stamp(conn)
        publish(conn, MAIL_TRIAGED, {"mail_id": 1})
        assert merge.evidence_stamp(conn) == before


# --- AI 정리 --------------------------------------------------------------------------------------


def recent_job(store: Store) -> RecentJob:
    return RecentJob(
        store.blobs,
        store.data_dir / "okf",
        lambda *_: "indexed",
        None,
        batch_size=1,
        clock=lambda: datetime(2026, 1, 5, 3),
    )


def test_recent_scans_and_closing_files_stay_outside(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    with store.batch() as conn:
        for mid in (1, 2):
            add_mail(conn, mid)
    run(store, recent_job(store))
    cards = ThreadCardWriter(store.writer, store.data_dir / "okf", lambda *_: "indexed")
    assert cards.exists(1) and cards.exists(2)
    calls: list[str] = []
    outside_only(monkeypatch, store, recent, "pending_work", calls)
    outside_only(monkeypatch, store, InterpretationWriter, "prune", calls)
    outside_only(monkeypatch, store, InterpretationWriter, "indexes", calls)
    outside_only(monkeypatch, store, ai_okf, "write", calls)
    run(store, recent_job(store))
    assert calls.count("pending_work") == 2  # 시작 목록과 끝의 남은 수
    assert calls.count("prune") == calls.count("indexes") == 1


def test_recent_interrupted_before_closing_files_publishes_missing_card_again(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """카드 문서를 쓰기 전에 멈추면 문서가 여전히 없으므로 이어 할 때 이벤트를 다시 내고 문서를 쓴다."""
    with store.batch() as conn:
        add_mail(conn, 1)
    run(store, recent_job(store))
    cards = ThreadCardWriter(store.writer, store.data_dir / "okf", lambda *_: "indexed")
    (cards.root / cards.relative(1)).unlink()
    before = len(events(store, "thread.interpreted"))
    original = RecentJob._write_closing

    def broken(*_: Any) -> None:
        raise OSError("디스크 오류")

    monkeypatch.setattr(RecentJob, "_write_closing", broken)
    runner = JobRunner(store, {RECENT: recent_job(store)})
    jid = runner.submit(RECENT)
    assert runner.run(jid) == JobState.FAILED
    assert not cards.exists(1)
    assert len(events(store, "thread.interpreted")) == before + 1
    monkeypatch.setattr(RecentJob, "_write_closing", original)
    assert JobRunner(store, {RECENT: recent_job(store)}).run(jid) == JobState.DONE
    assert cards.exists(1)
    assert events(store, "thread.interpreted")[before:] == [{"thread_id": 1}] * 2


# --- 빌드 -----------------------------------------------------------------------------------------


def test_wave_selection_and_counts_stay_outside_and_keep_request_changes(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """남은 메일 조회는 트랜잭션 밖이고, 그 사이 '지금 AI 정리'가 빌드 설정에 더한 값은 남는다."""
    with store.batch() as conn:
        add_mail(conn, 1)
    calls: list[str] = []
    outside_only(monkeypatch, store, worker_module, "pending_pipeline_count", calls)
    original = worker_module.pending_pipeline
    picked: list[list[int]] = []

    def select(conn: sqlite3.Connection, limit: int, cutoff: str | None = None) -> list[int]:
        assert not store.writer.in_transaction
        ids = original(conn, limit, cutoff)
        if not picked:
            with store.batch() as other:
                other.execute("UPDATE build SET params=json_set(params,'$.ai_now',json('true'))")
        picked.append(ids)
        return ids

    monkeypatch.setattr(worker_module, "pending_pipeline", select)

    bid = enqueue(store, "sync")
    worker = BuildWorker(
        Settings(data_dir=store.data_dir), lambda *_: {name: NoopJob() for name in worker_module.PIPELINE}
    )
    # 아무 단계도 메일을 처리하지 않으므로 다음 물결이 이어진다. 첫 물결만 보고 멈춘다.
    monkeypatch.setattr(worker_module.BuildWorker, "_next_wave", staticmethod(_once(store)))
    assert worker.run_next(store)
    options = json.loads(store.writer.execute("SELECT params FROM build WHERE id=?", (bid,)).fetchone()[0])
    assert options["wave_mail_ids"] == {"1": [1]}
    assert options["wave_total_mails"] == 1
    assert options["ai_now"] is True
    assert calls.count("pending_pipeline_count") == 2  # 전체 수와 물결 끝의 남은 수


def _once(store: Store) -> Callable[[Store, int], bool]:
    real = BuildWorker._next_wave

    def stop(target: Store, bid: int) -> bool:
        real(target, bid)
        return False

    return stop


# --- 보유 시간 ------------------------------------------------------------------------------------


@pytest.mark.timing
def test_background_write_transactions_stay_short_on_many_mails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """메일 수에 비례하는 일이 트랜잭션에 남으면 실패한다. 한도는 slow_write 기준(2초)의 절반이다."""
    count, limit = 1000, 1.0
    store = open_store(tmp_path)
    store.background = True
    with store.batch() as conn:
        for mid in range(1, count + 1):
            add_mail(conn, mid, f"공정 확인 {mid % 100}")
    held: list[tuple[float, str]] = []
    original = Store.batch

    @contextmanager
    def batch(self: Store) -> Iterator[sqlite3.Connection]:
        with original(self) as conn:
            started = perf_counter()
            yield conn
            held.append((perf_counter() - started, str(current[0])))

    monkeypatch.setattr(Store, "batch", batch)
    current = [""]
    for handler in (
        NormalizeJob(store.blobs, batch_size=1),
        OkfRenderJob(tmp_path / "okf", batch_size=50),
        recent_job(store),
        OkfRenderJob(tmp_path / "okf", batch_size=50),
    ):
        current[0] = handler.kind
        run(store, handler)
    current[0] = "build"
    enqueue(store, "nightly")
    noop = NoopJob()
    worker = BuildWorker(Settings(data_dir=tmp_path), lambda *_: dict.fromkeys(worker_module.PIPELINE, noop))
    worker.run_next(store)
    store.close()
    assert {kind for _, kind in held} >= {NORMALIZE, OKF_RENDER, RECENT, "build"}
    longest = sorted(held, reverse=True)[:5]
    assert longest[0][0] < limit, longest


# --- 모델 내리기 ----------------------------------------------------------------------------------


@pytest.mark.parametrize("lanes", [1, 4])
def test_recent_unloads_models_outside_and_still_saves_the_measurement(
    store: Store, monkeypatch: pytest.MonkeyPatch, lanes: int
) -> None:
    """꺼지거나 바쁜 로컬 모델 서버를 기다리는 동안 쓰기 잠금을 잡지 않는다."""
    with store.batch() as conn:
        add_mail(conn, 1)
    released: list[str] = []

    def release(conn: sqlite3.Connection, stage: str) -> None:
        assert not store.writer.in_transaction
        released.append(stage)
        conn.execute("INSERT OR REPLACE INTO setting VALUES ('gpu.test',?)", (json.dumps(stage),))

    job = recent_job(store)
    job.files.release = job.mails.release = release
    monkeypatch.setattr(job, "_lanes", lambda: lanes)
    job.files.loaded = "image_text"  # 앞 묶음이 이미지를 읽어 모델을 올려 둔 상태
    run(store, job)
    assert released == ["image_text"]
    assert job.files.loaded is None
    saved = store.writer.execute("SELECT value FROM setting WHERE key='gpu.test'").fetchone()
    assert json.loads(saved[0]) == "image_text"


def test_external_stages_do_not_ask_the_local_ollama(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    """등재 판정은 판정마다, 해석은 모델을 내릴 때마다 묻는다. 꺼진 Ollama는 물을 때마다 2초가 걸린다."""
    asked: list[str | None] = []
    monkeypatch.setattr(assembly, "remember_ollama", lambda _conn, model, **_: asked.append(model))
    monkeypatch.setattr(assembly, "release_model", lambda *_: None)
    save_endpoint(store.config, Endpoint("company", EndpointKind.OPENAI, "https://fake.invalid/v1"))
    gateway = LlmGateway(MemoryCredentialStore(), lambda *_: GenericFakeChatModel(messages=iter([])))

    def ask(endpoint: str) -> None:
        for stage in (TRIAGE_STAGE, VISION_STAGE):
            save_stage(store.config, replace(load_stage(store.config, stage), endpoint=endpoint, model="m"))
        jobs = assembly.handlers(store, Settings(data_dir=store.data_dir), gateway)
        jobs[TRIAGE].classify.loaded(store.writer)  # type: ignore[attr-defined]
        jobs[RECENT].files.release(store.writer, VISION_STAGE)  # type: ignore[attr-defined]

    ask("company")
    assert asked == []
    ask("ollama")
    assert asked == ["m", "m"]
