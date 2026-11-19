"""적재 중 멈춤·요청 응답 시간(초기 구축 설계 "멈춤·요청 응답 시간")의 회귀 시험. 가짜 모델만 쓴다."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from mailmgr.app import server
from mailmgr.app.assembly import open_store
from mailmgr.app.build.worker import BuildWorker, enqueue
from mailmgr.app.config import Settings
from mailmgr.core.jobs import BatchContext, BatchResult, GpuLease, JobRunner, JobState
from mailmgr.core.jobs.gpu import GpuMemory
from mailmgr.core.store import Store
from mailmgr.features.triage.domain.rules import MailFacts
from mailmgr.features.triage.service import TRIAGE, TriageJob

MAILS = 4
GRACE = 1.0  # 시험용으로 줄인 "5초"
RESPONSE = 0.5


def add_mails(store: Store, count: int = MAILS) -> list[int]:
    for mid in range(1, count + 1):
        # 보낸 사람·제목이 모두 달라 규칙·재사용 없이 메일마다 LLM 판정을 부른다.
        store.writer.execute(
            "INSERT INTO mail(id,sender_address,subject,created_at) VALUES (?,?,?,'now')",
            (mid, f"person{mid}@example.test", f"업무 협의 {mid}"),
        )
        store.writer.execute(
            "INSERT INTO mail_body(mail_id,body_source,new_body_md,normalizer_version)"
            " VALUES (?,'plain','검토 부탁드립니다',2)",
            (mid,),
        )
    return list(range(1, count + 1))


def answer(facts: MailFacts) -> tuple[str, None]:
    mid = int((facts.subject or "0").split()[-1])
    state = "record_only" if mid % 2 else "indexed"
    return json.dumps({"state": state, "confidence": 0.9, "reason": "시험"}), None


class Classifier:
    """block_on번째 호출(1부터)만 release가 올 때까지 붙잡는 가짜 분류기."""

    def __init__(self, block_on: int | None = None, crash_on: int | None = None) -> None:
        self.block_on, self.crash_on = block_on, crash_on
        self.calls: list[int] = []
        self.blocked = threading.Event()
        self.release = threading.Event()
        self.lock = threading.Lock()

    def __call__(self, conn: object, facts: MailFacts) -> tuple[str, None]:
        with self.lock:
            self.calls.append(int((facts.subject or "0").split()[-1]))
            number = len(self.calls)
        if number == self.crash_on:
            raise Crash()
        if number == self.block_on:
            self.blocked.set()
            self.release.wait(20)
        return answer(facts)


class Crash(BaseException):
    """프로세스 강제 종료 흉내: 항목 격리(Exception)를 지나 실행기 밖으로 나간다."""


def results(store: Store) -> list[tuple[Any, ...]]:
    return [
        tuple(r)
        for r in store.writer.execute(
            "SELECT t.mail_id,t.state,t.decided_by,t.rule_id,s.state FROM triage_result t"
            " JOIN mail_status s ON s.mail_id=t.mail_id ORDER BY t.mail_id,t.id"
        )
    ]


@pytest.fixture
def baseline(tmp_path: Path) -> list[tuple[Any, ...]]:
    """중단 없이 끝까지 돈 결과."""
    store = open_store(tmp_path / "baseline")
    ids = add_mails(store)
    runner = JobRunner(store, {TRIAGE: TriageJob(Classifier())})
    assert runner.run(runner.submit(TRIAGE, {"mail_ids": ids})) == JobState.DONE
    try:
        return results(store)
    finally:
        store.close()


def timed(call: Callable[[], Any]) -> tuple[Any, float]:
    started = time.perf_counter()
    value = call()
    return value, time.perf_counter() - started


def wait_until(predicate: Callable[[], bool], timeout: float) -> float:
    started = time.perf_counter()
    while not predicate():
        assert time.perf_counter() - started < timeout, "기다린 상태가 오지 않았습니다"
        time.sleep(0.02)
    return time.perf_counter() - started


def build_state(store: Store, bid: int) -> str:
    return str(store.writer.execute("SELECT state FROM build WHERE id=?", (bid,)).fetchone()[0])


@pytest.fixture
def app_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Callable[[BuildWorker], TestClient]]:
    monkeypatch.setattr(server.SearchRuntime, "start_warmup", lambda self: None)
    clients: list[TestClient] = []

    def make(worker: BuildWorker) -> TestClient:
        monkeypatch.setattr(server, "BuildWorker", lambda _: worker)
        client = TestClient(server.create_app(Settings(data_dir=tmp_path)), base_url="http://127.0.0.1:8765")
        client.__enter__()
        clients.append(client)
        return client

    yield make
    for client in clients:
        client.__exit__(None, None, None)


@pytest.mark.timing
@pytest.mark.parametrize("action", ["pause", "cancel"])
def test_slow_triage_item_is_dropped_within_grace_and_resume_matches_baseline(
    tmp_path: Path,
    app_client: Callable[[BuildWorker], TestClient],
    baseline: list[tuple[Any, ...]],
    action: str,
) -> None:
    store = open_store(tmp_path)
    ids = add_mails(store)
    classify = Classifier(block_on=2)
    worker = BuildWorker(
        Settings(data_dir=tmp_path),
        lambda *_: {TRIAGE: TriageJob(classify, config=store.config, stop_grace=GRACE)},
    )
    bid = enqueue(store, "retry", steps=[(TRIAGE, {"mail_ids": ids})])
    assert bid is not None
    client = app_client(worker)
    try:
        assert classify.blocked.wait(10)
        # 첫 메일은 이미 저장되었고 진행 수도 한 통 올랐다. LLM 응답을 기다리는 동안 쓰기 잠금이 없다.
        first = classify.calls[0]
        assert [r[0] for r in results(store)] == [first]
        step = client.get("/api/builds/current").json()["items"][0]["steps"][0]
        assert step["progress_done"] == 1
        other = sqlite3.connect(store.db_path, timeout=RESPONSE)
        try:
            _, seconds = timed(lambda: other.execute("BEGIN IMMEDIATE").connection.execute("ROLLBACK"))
        finally:
            other.close()
        assert seconds < RESPONSE

        response, seconds = timed(lambda: client.post(f"/api/builds/{bid}/{action}"))
        assert response.status_code == 200 and seconds < RESPONSE
        expected = "paused" if action == "pause" else "cancelled"
        stopped = wait_until(lambda: build_state(store, bid) == expected, GRACE + 3)
        assert stopped < GRACE + 1.5
        # 끊긴 메일은 쓰지 않았고 실패로 세지 않는다.
        assert [r[0] for r in results(store)] == [first]
        assert store.writer.execute("SELECT COUNT(*) FROM job_failure").fetchone()[0] == 0
        assert store.writer.execute("SELECT COUNT(*) FROM ai_run").fetchone()[0] == 0
        if action == "cancel":
            assert client.get(f"/api/builds/{bid}/failures").json() == {"items": []}
            return
        classify.release.set()
        response, seconds = timed(lambda: client.post(f"/api/builds/{bid}/resume"))
        assert response.status_code == 200 and seconds < RESPONSE
        wait_until(lambda: build_state(store, bid) == "done", 10)
        assert results(store) == baseline
        # 재개하면 끊긴 메일부터 다시 판정한다.
        assert classify.calls.count(classify.calls[1]) == 2
        assert sorted(set(classify.calls)) == ids
        assert store.writer.execute("SELECT COUNT(*) FROM job_failure").fetchone()[0] == 0
    finally:
        classify.release.set()
        store.close()


@pytest.mark.slow
@pytest.mark.timing
def test_default_grace_stops_slow_item_within_spec(
    tmp_path: Path, app_client: Callable[[BuildWorker], TestClient]
) -> None:
    """기본 끊기 기준(4초)에 되돌리기·기록 시간을 더해도 멈춤 요청 뒤 5초 안에 멈춘다(명세 기준)."""
    store = open_store(tmp_path)
    ids = add_mails(store)
    classify = Classifier(block_on=2)
    worker = BuildWorker(
        Settings(data_dir=tmp_path), lambda *_: {TRIAGE: TriageJob(classify, config=store.config)}
    )
    bid = enqueue(store, "retry", steps=[(TRIAGE, {"mail_ids": ids})])
    assert bid is not None
    client = app_client(worker)
    try:
        assert classify.blocked.wait(10)
        asked = time.perf_counter()
        assert client.post(f"/api/builds/{bid}/pause").status_code == 200
        while build_state(store, bid) != "paused" and time.perf_counter() - asked < 10:
            time.sleep(0.02)
        assert build_state(store, bid) == "paused"
        assert time.perf_counter() - asked < 5.0
    finally:
        classify.release.set()
        store.close()


@pytest.mark.timing
def test_pause_request_withdrawn_by_resume_keeps_running(
    tmp_path: Path, app_client: Callable[[BuildWorker], TestClient], baseline: list[tuple[Any, ...]]
) -> None:
    store = open_store(tmp_path)
    ids = add_mails(store)
    classify = Classifier(block_on=2)
    worker = BuildWorker(
        Settings(data_dir=tmp_path),
        lambda *_: {TRIAGE: TriageJob(classify, config=store.config, stop_grace=GRACE)},
    )
    bid = enqueue(store, "retry", steps=[(TRIAGE, {"mail_ids": ids})])
    assert bid is not None
    client = app_client(worker)
    try:
        assert classify.blocked.wait(10)
        assert client.post(f"/api/builds/{bid}/pause").status_code == 200
        assert client.get("/api/builds/current").json()["items"][0]["pausing"] is True
        # 일시정지하는 중에 누른 재개는 메모리의 멈춤 요청만 철회한다.
        response, seconds = timed(lambda: client.post(f"/api/builds/{bid}/resume"))
        assert response.status_code == 200 and seconds < RESPONSE
        assert client.get("/api/builds/current").json()["items"][0]["pausing"] is False
        time.sleep(GRACE + 0.3)
        assert build_state(store, bid) == "running"
        classify.release.set()
        wait_until(lambda: build_state(store, bid) == "done", 10)
        assert results(store) == baseline
        assert len(classify.calls) == len(ids)
    finally:
        classify.release.set()
        store.close()


def test_crash_mid_triage_keeps_processed_mails_and_does_not_redo_them(
    tmp_path: Path, baseline: list[tuple[Any, ...]]
) -> None:
    store = open_store(tmp_path)
    ids = add_mails(store)
    crashing = Classifier(crash_on=3)
    runner = JobRunner(store, {TRIAGE: TriageJob(crashing, config=store.config)})
    jid = runner.submit(TRIAGE, {"mail_ids": ids})
    with pytest.raises(Crash):
        runner.run(jid)
    # 강제 종료 전 두 통은 메일마다 커밋되어 남는다.
    done = [r[0] for r in results(store)]
    assert done == sorted(crashing.calls[:2])
    assert store.writer.execute("SELECT progress_done FROM job WHERE id=?", (jid,)).fetchone()[0] == 2
    store.close()

    store = open_store(tmp_path)
    again = Classifier()
    runner = JobRunner(store, {TRIAGE: TriageJob(again, config=store.config)})
    assert runner.run(jid) == JobState.DONE
    assert sorted(again.calls) == sorted(set(ids) - set(done))
    assert results(store) == baseline
    assert store.writer.execute("SELECT progress_done FROM job WHERE id=?", (jid,)).fetchone()[0] == len(ids)
    store.close()


class GpuWaitJob:
    """GPU 자리가 날 때까지 기다리는 단계(필요량이 가용량보다 커서 계속 기다린다)."""

    kind = "search.index"

    def __init__(self) -> None:
        self.lease = GpuLease(
            {"ollama": lambda: None, "embedding": lambda: None},
            checker=lambda user, model: GpuMemory(required_gb=10, available_gb=0),
            poll_seconds=0.05,
        )

    def prepare_batch(self, ctx: BatchContext, cursor: object) -> None:
        self.lease.acquire("embedding")

    def run_batch(self, ctx: BatchContext, cursor: object) -> BatchResult:
        return BatchResult(None, 1, True)


@pytest.mark.timing
@pytest.mark.parametrize("blocker", ["gpu", "slow_item"])
def test_control_requests_answer_while_worker_waits(
    tmp_path: Path, app_client: Callable[[BuildWorker], TestClient], blocker: str
) -> None:
    store = open_store(tmp_path)
    ids = add_mails(store)
    classify = Classifier(block_on=1)
    jobs: dict[str, Any] = {TRIAGE: TriageJob(classify, config=store.config, stop_grace=GRACE)}
    if blocker == "gpu":
        jobs["search.index"] = GpuWaitJob()
    worker = BuildWorker(Settings(data_dir=tmp_path), lambda *_: jobs)
    running = enqueue(
        store, "retry", steps=[("search.index" if blocker == "gpu" else TRIAGE, {"mail_ids": ids})]
    )
    other = enqueue(store, "retry", steps=[(TRIAGE, {"mail_ids": ids})])
    assert running is not None and other is not None
    with store.batch() as conn:
        conn.execute("UPDATE build SET state='paused',pause_reason='user' WHERE id=?", (other,))
    client = app_client(worker)
    try:
        if blocker == "gpu":
            wait_until(lambda: worker.gpu_waiting(running) is not None, 10)
        else:
            assert classify.blocked.wait(10)
        # 적재 스레드 연결이 꼭 필요한 일도 대기 중에 처리한다.
        assert worker.execute(lambda own: "drained").result(timeout=2) == "drained"

        response, seconds = timed(lambda: client.post(f"/api/builds/{other}/resume"))
        assert response.status_code == 200 and seconds < RESPONSE
        assert build_state(store, other) == "queued"
        response, seconds = timed(lambda: client.post("/api/builds/resume-now"))
        assert response.status_code == 200 and seconds < RESPONSE
        response, seconds = timed(lambda: client.post("/api/runs/hourly"))
        assert response.status_code == 200 and seconds < RESPONSE
        assert response.json()["status"] == "skipped"
        response, seconds = timed(
            lambda: client.post("/api/settings/gpu", json={"model": "gemma4:e4b", "required_gb": 5})
        )
        assert response.status_code == 200 and seconds < RESPONSE
        response, seconds = timed(lambda: client.post(f"/api/builds/{other}/cancel"))
        assert response.status_code == 200 and seconds < RESPONSE
        assert build_state(store, other) == "cancelled"

        response, seconds = timed(lambda: client.post(f"/api/builds/{running}/cancel"))
        assert response.status_code == 200 and seconds < RESPONSE
        stopped = wait_until(lambda: build_state(store, running) == "cancelled", GRACE + 3)
        assert stopped < GRACE + 1.5
        assert store.writer.execute("SELECT COUNT(*) FROM triage_result").fetchone()[0] == 0
    finally:
        classify.release.set()
        store.close()


@pytest.mark.timing
def test_attachment_extract_checks_stop_per_file_and_drops_slow_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mailmgr.features.attachments import service
    from mailmgr.features.attachments.service import EXTRACT, ExtractJob
    from mailmgr.features.triage.service import current_state

    store = open_store(tmp_path)
    store.writer.execute("INSERT INTO mail(id,subject,created_at) VALUES (1,'첨부','now')")
    store.writer.execute(
        "INSERT INTO triage_result(mail_id,state,decided_by,decided_at) VALUES (1,'indexed','rule','now')"
    )
    names = ["a.txt", "b.txt", "c.txt"]
    for ordinal, name in enumerate(names):
        digest = store.blobs.put(f"{name} 본문 내용입니다".encode())
        store.writer.execute(
            "INSERT INTO attachment(mail_id,ordinal,filename,mime,size,blob_hash,method)"
            " VALUES (1,?,?,'text/plain',10,?,'file')",
            (ordinal, name, digest),
        )
    real = service.extract
    calls: list[str | None] = []
    release = threading.Event()

    def slow(data: bytes, filename: str | None, mime: str | None, **kwargs: Any) -> Any:
        calls.append(filename)
        if filename == "b.txt":
            release.wait(20)
        return real(data, filename, mime, **kwargs)

    monkeypatch.setattr(service, "extract", slow)
    stop = threading.Event()
    runner = JobRunner(
        store, {EXTRACT: ExtractJob(store.blobs, current_state, batch_size=1, stop_grace=GRACE)}
    )
    jid = runner.submit(EXTRACT, {"mail_ids": [1]})
    try:
        threading.Timer(0.3, stop.set).start()
        state, seconds = timed(lambda: runner.run(jid, stop_requested=stop.is_set))
        assert state == JobState.PAUSED
        # 파일을 읽는 동안 쓰기 트랜잭션이 없고, 느린 파일은 멈춤 요청 뒤 grace 안에 끊는다.
        assert seconds < 0.3 + GRACE + 0.5
        assert calls == ["a.txt", "b.txt"]
        assert store.writer.execute("SELECT COUNT(*) FROM attachment_text").fetchone()[0] == 0
        assert store.writer.execute("SELECT COUNT(*) FROM job_failure").fetchone()[0] == 0
        release.set()
        stop.clear()
        assert runner.run(jid, stop_requested=stop.is_set) == JobState.DONE
        assert [
            r[0] for r in store.writer.execute("SELECT status FROM attachment_text ORDER BY blob_hash")
        ] == ["done"] * 3
    finally:
        release.set()
        store.close()


def add_interpretation_mails(store: Store, count: int = 3) -> None:
    """첨부 하나씩 있는 메일: 첨부 설명 → 메일 해석 순서로 LLM을 부른다."""
    with store.batch() as conn:
        for mid in range(1, count + 1):
            conn.execute(
                "INSERT INTO mail(id,subject,received_at,created_at) VALUES (?,?,?,'2026-11-09')",
                (mid, str(mid), f"2026-11-0{mid}T09:00:00Z"),
            )
            conn.execute(
                "INSERT INTO mail_body(mail_id,body_source,new_body_md,normalizer_version)"
                " VALUES (?,'plain',?,1)",
                (mid, "업무 자료 " * 50),
            )
            conn.execute(
                "INSERT INTO triage_result(mail_id,state,decided_by,decided_at)"
                " VALUES (?,'indexed','rule','2026-11-09')",
                (mid,),
            )
            blob = store.blobs.put(f"첨부 {mid}".encode())
            conn.execute(
                "INSERT INTO attachment(mail_id,ordinal,filename,blob_hash,method) VALUES (?,0,?,?,'file')",
                (mid, f"{mid}.txt", blob),
            )
            conn.execute(
                "INSERT INTO attachment_text(blob_hash,status,text_md,extractor,extractor_version,created_at)"
                " VALUES (?,'done',?,'test',1,'2026-11-09')",
                (blob, f"첨부 {mid} 내용"),
            )


class SlowModels:
    """block_on번째 모델 호출만 release가 올 때까지 붙잡는 가짜 해석 모델."""

    def __init__(self, block_on: int | None = None) -> None:
        self.block_on = block_on
        self.calls: list[str] = []
        self.blocked = threading.Event()
        self.release = threading.Event()
        self.lock = threading.Lock()

    def __call__(self, ep: Any, st: Any, key: Any) -> Any:
        from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
        from langchain_core.messages import AIMessage

        from mailmgr.features.interpretation.service import DESCRIPTION_STAGE

        owner = self

        class Model(GenericFakeChatModel):
            def invoke(self, input: Any, *args: Any, **kwargs: Any) -> AIMessage:
                with owner.lock:
                    owner.calls.append(st.stage)
                    number = len(owner.calls)
                if number == owner.block_on:
                    owner.blocked.set()
                    owner.release.wait(20)
                if st.stage == DESCRIPTION_STAGE:
                    return AIMessage("첨부 설명")
                value = json.loads(input[-1].content)
                relations = [{"id": ref["id"], "relation": "관련 자료"} for ref in value["files"]]
                reply = {"summary": "요약 " + value["title"], "relations": relations}
                return AIMessage(json.dumps(reply, ensure_ascii=False))

        return Model(messages=iter([]))


def interpretation_handlers(store: Store, models: SlowModels) -> dict[str, Any]:
    from datetime import datetime

    from mailmgr.core.llm import LlmGateway, MemoryCredentialStore
    from mailmgr.features.interpretation.recent import RECENT, RecentJob
    from mailmgr.features.triage.service import current_state

    gateway = LlmGateway(MemoryCredentialStore(), store.data_dir / "logs", models)
    return {
        RECENT: RecentJob(
            store.blobs,
            store.data_dir / "okf",
            current_state,
            gateway,
            clock=lambda: datetime(2026, 11, 9, 3),  # 해석 시간대 안
            batch_size=1,
            stop_grace=GRACE,
        )
    }


def interpretation_results(store: Store) -> list[Any]:
    return [
        [tuple(r) for r in store.writer.execute(sql)]
        for sql in (
            "SELECT mail_id,status,summary,summary_method,input_hash FROM mail_interpretation"
            " ORDER BY mail_id",
            "SELECT a.mail_id,i.status,i.description FROM attachment_interpretation i"
            " JOIN attachment a ON a.blob_hash=i.blob_hash ORDER BY a.mail_id",
            "SELECT mail_id,kind,seq,relation,status FROM file_relation ORDER BY mail_id,seq",
        )
    ]


@pytest.mark.timing
@pytest.mark.parametrize("action", ["pause", "cancel"])
def test_slow_interpretation_item_stops_within_grace_and_requests_answer(
    tmp_path: Path, app_client: Callable[[BuildWorker], TestClient], action: str
) -> None:
    from mailmgr.features.interpretation.recent import RECENT

    reference = open_store(tmp_path / "reference")
    add_interpretation_mails(reference)
    runner = JobRunner(reference, interpretation_handlers(reference, SlowModels()))
    assert runner.run(runner.submit(RECENT)) == JobState.DONE
    baseline = interpretation_results(reference)
    reference.close()
    assert len(baseline[0]) == 3 and len(baseline[1]) == 3

    store = open_store(tmp_path)
    add_interpretation_mails(store)
    models = SlowModels(block_on=2)  # 첫 항목을 저장한 뒤 두 번째 호출에서 붙잡는다
    worker = BuildWorker(Settings(data_dir=tmp_path), lambda s, _: interpretation_handlers(s, models))
    bid = enqueue(store, "retry", steps=[(RECENT, {})])
    other = enqueue(store, "retry", steps=[(RECENT, {})])
    assert bid is not None and other is not None
    with store.batch() as conn:
        conn.execute("UPDATE build SET state='paused',pause_reason='user' WHERE id=?", (other,))
    client = app_client(worker)
    try:
        assert models.blocked.wait(10)
        saved = interpretation_results(store)
        assert sum(len(rows) for rows in saved) >= 1  # 첫 항목은 바로 저장되었다
        # 모델 응답을 기다리는 동안 쓰기 잠금이 없고 다른 요청도 바로 답한다.
        other_conn = sqlite3.connect(store.db_path, timeout=RESPONSE)
        try:
            _, seconds = timed(lambda: other_conn.execute("BEGIN IMMEDIATE").connection.execute("ROLLBACK"))
        finally:
            other_conn.close()
        assert seconds < RESPONSE
        response, seconds = timed(lambda: client.post("/api/runs/hourly"))
        assert response.status_code == 200 and seconds < RESPONSE
        response, seconds = timed(lambda: client.post(f"/api/builds/{other}/resume"))
        assert response.status_code == 200 and seconds < RESPONSE
        # 다른 빌드가 같은 메일을 이어 처리하지 않게 대기 중에 취소한다.
        response, seconds = timed(lambda: client.post(f"/api/builds/{other}/cancel"))
        assert response.status_code == 200 and seconds < RESPONSE
        assert build_state(store, other) == "cancelled"
        assert worker.execute(lambda own: "drained").result(timeout=2) == "drained"

        response, seconds = timed(lambda: client.post(f"/api/builds/{bid}/{action}"))
        assert response.status_code == 200 and seconds < RESPONSE
        expected = "paused" if action == "pause" else "cancelled"
        stopped = wait_until(lambda: build_state(store, bid) == expected, GRACE + 3)
        assert stopped < GRACE + 1.5
        # 끊긴 항목은 쓰지 않았고 실패로 세지 않는다.
        assert interpretation_results(store) == saved
        assert store.writer.execute("SELECT COUNT(*) FROM job_failure").fetchone()[0] == 0
        if action == "cancel":
            assert client.get(f"/api/builds/{bid}/failures").json() == {"items": []}
            return
        models.release.set()
        response, seconds = timed(lambda: client.post(f"/api/builds/{bid}/resume"))
        assert response.status_code == 200 and seconds < RESPONSE
        wait_until(lambda: build_state(store, bid) == "done", 15)
        assert interpretation_results(store) == baseline
        assert store.writer.execute("SELECT COUNT(*) FROM job_failure").fetchone()[0] == 0
    finally:
        models.release.set()
        store.close()


@pytest.mark.timing
def test_interpretation_gpu_wait_is_outside_transaction_and_requests_answer(
    tmp_path: Path, app_client: Callable[[BuildWorker], TestClient]
) -> None:
    from mailmgr.features.interpretation.recent import RECENT, RecentJob

    store = open_store(tmp_path)
    add_interpretation_mails(store)
    holder = GpuWaitJob()  # 빌드가 GPU 대기를 설정하는 임대(search.index)를 해석도 함께 쓴다
    models = SlowModels()

    def factory(s: Store, _: Settings) -> dict[str, Any]:
        jobs = interpretation_handlers(s, models)
        job: RecentJob = jobs[RECENT]
        job.files.acquire_model = job.mails.acquire_model = lambda stage: holder.lease.acquire(
            "ollama", stage
        )
        return {**jobs, "search.index": holder}

    worker = BuildWorker(Settings(data_dir=tmp_path), factory)
    bid = enqueue(store, "retry", steps=[(RECENT, {})])
    assert bid is not None
    client = app_client(worker)
    try:
        wait_until(lambda: worker.gpu_waiting(bid) is not None, 10)
        other_conn = sqlite3.connect(store.db_path, timeout=RESPONSE)
        try:
            _, seconds = timed(lambda: other_conn.execute("BEGIN IMMEDIATE").connection.execute("ROLLBACK"))
        finally:
            other_conn.close()
        assert seconds < RESPONSE
        assert worker.execute(lambda own: "drained").result(timeout=2) == "drained"
        response, seconds = timed(lambda: client.post("/api/runs/hourly"))
        assert response.status_code == 200 and seconds < RESPONSE
        response, seconds = timed(lambda: client.post(f"/api/builds/{bid}/cancel"))
        assert response.status_code == 200 and seconds < RESPONSE
        stopped = wait_until(lambda: build_state(store, bid) == "cancelled", GRACE + 3)
        assert stopped < GRACE + 1.5
        assert interpretation_results(store) == [[], [], []]
        assert models.calls == []
    finally:
        store.close()


class BusyWriterJob:
    """짧은 쓰기 트랜잭션(묶음 하나 30ms)을 쉬지 않고 이어 여는 적재 단계(합성 5만 통 원본 확보 흉내)."""

    def __init__(self) -> None:
        self.batches = 0

    def run_batch(self, ctx: BatchContext, cursor: object) -> BatchResult:
        ctx.conn.execute(
            "INSERT INTO setting(key,value) VALUES ('test.busy','1')"
            " ON CONFLICT(key) DO UPDATE SET value=value+1"
        )
        time.sleep(0.03)
        self.batches += 1
        return BatchResult(None, 1, False)


@pytest.mark.timing
def test_request_writes_are_not_starved_by_back_to_back_loader_transactions(
    tmp_path: Path, app_client: Callable[[BuildWorker], TestClient]
) -> None:
    """설계 "쓰기 잠금 공정성": 요청 쪽 쓰기가 기다리면 적재 스레드는 다음 트랜잭션을 열지 않고 양보한다."""
    store = open_store(tmp_path)
    busy = BusyWriterJob()
    worker = BuildWorker(Settings(data_dir=tmp_path), lambda *_: {"test.busy": busy})
    running = enqueue(store, "retry", steps=[("test.busy", {})])
    other = enqueue(store, "retry", steps=[("test.busy", {})])
    assert running is not None and other is not None
    with store.batch() as conn:
        conn.execute("UPDATE build SET state='paused',pause_reason='user' WHERE id=?", (other,))
    client = app_client(worker)
    try:
        wait_until(lambda: busy.batches >= 5, 10)
        for _ in range(3):
            response, seconds = timed(lambda: client.post("/api/runs/hourly"))
            assert response.status_code == 200 and seconds < RESPONSE, seconds
            assert response.json()["status"] == "skipped"
        response, seconds = timed(lambda: client.post(f"/api/builds/{other}/resume"))
        assert response.status_code == 200 and seconds < RESPONSE, seconds
        assert build_state(store, other) == "queued"
        response, seconds = timed(lambda: client.post("/api/builds/resume-now"))
        assert response.status_code == 200 and seconds < RESPONSE, seconds
        with store.batch() as conn:
            conn.execute("UPDATE build SET state='paused',pause_reason='user' WHERE id=?", (other,))
        response, seconds = timed(lambda: client.post(f"/api/builds/{other}/cancel"))
        assert response.status_code == 200 and seconds < RESPONSE, seconds
        assert build_state(store, other) == "cancelled"
        # 양보한 뒤에도 적재는 계속 진행한다.
        before = busy.batches
        wait_until(lambda: busy.batches >= before + 5, 5)
        assert build_state(store, running) == "running"
    finally:
        store.close()
