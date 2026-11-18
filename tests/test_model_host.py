from __future__ import annotations

import ctypes
import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from mailmgr.app.model_host import ModelHost, ModelProcessLost, RemoteEmbedding, RemoteTokenizer
from mailmgr.app.model_host.client import ModelOperationError
from mailmgr.core.embedding import EmbeddingNotReady
from mailmgr.core.jobs import JobInterrupted, call_with_stop
from model_host_support import FakeBackend


@pytest.fixture
def host(tmp_path: Path) -> Iterator[ModelHost]:
    model = ModelHost(tmp_path, factory=FakeBackend)
    model.call("echo", "ready")
    assert model.wait_query()
    yield model
    model.close()


def wait_until(predicate: object, seconds: float = 5) -> None:
    deadline = time.monotonic() + seconds
    while not predicate():  # type: ignore[operator]
        assert time.monotonic() < deadline
        time.sleep(0.01)


def test_concurrent_request_pairing(host: ModelHost) -> None:
    with ThreadPoolExecutor(max_workers=16) as executor:
        results = list(executor.map(lambda n: host.call("echo", n), range(120)))
    assert results == list(range(120))


@pytest.mark.timing
def test_dialogue_overtakes_two_second_ingest(host: ModelHost) -> None:
    _, slow = host.submit("sleep", 2, "ingest-result", lane="ingest")
    time.sleep(0.05)
    started = time.monotonic()
    assert host.call("echo", "query") == "query"
    assert time.monotonic() - started < 0.5
    assert not slow.done()
    assert slow.result(timeout=3) == "ingest-result"


def test_abandoned_response_is_discarded_and_child_survives(host: ModelHost) -> None:
    pid = host.pid
    with pytest.raises(JobInterrupted):
        call_with_stop(lambda: host.call("sleep", 0.5, "secret", lane="ingest"), lambda: True, grace=0)
    wait_until(lambda: not host._pending)
    assert host.call("echo", "alive") == "alive"
    assert host.pid == pid
    time.sleep(0.6)
    assert not host._pending


def test_cancel_queued_ingest_does_not_execute_it(host: ModelHost) -> None:
    _, slow = host.submit("sleep", 0.5, "running", lane="ingest")
    number, cancelled = host.submit("echo", "must not run", lane="ingest")
    host.cancel(number)
    with pytest.raises(JobInterrupted):
        cancelled.result(timeout=1)
    assert slow.result(timeout=2) == "running"
    assert host.call("echo", "barrier", lane="ingest") == "barrier"
    assert host.call("calls").count("echo") == 2  # fixture와 barrier만, 취소한 echo 없음


@pytest.mark.timing
def test_direct_job_call_checks_stop_without_an_outer_helper_thread(
    host: ModelHost, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mailmgr.core.jobs.interrupt import background_work

    monkeypatch.setattr("mailmgr.app.model_host.client.STOP_GRACE_SECONDS", 0.05)
    started = time.monotonic()
    with background_work(lambda: True), pytest.raises(JobInterrupted):
        host.call("sleep", 2, "discard", lane="ingest")
    assert time.monotonic() - started < 0.4
    assert host.call("echo", "alive") == "alive"


def test_death_ends_all_waiters_and_next_request_restarts(host: ModelHost) -> None:
    pid = host.pid
    _, waiting = host.submit("sleep", 2, None, lane="ingest")
    with pytest.raises(ModelProcessLost):
        host.call("crash")
    with pytest.raises(ModelProcessLost):
        waiting.result(timeout=2)
    assert host.state == "restarting"
    assert host.call("echo", 5) == 5
    assert host.pid != pid


def test_three_crashes_stop_respawning_until_retry(host: ModelHost) -> None:
    for _ in range(3):
        with pytest.raises(ModelProcessLost):
            host.call("crash")
    assert host.state == "failed"
    with pytest.raises(ModelProcessLost):
        host.call("echo", "failed")
    assert host.pid is None
    host.retry()
    assert host.call("echo", "retried") == "retried"
    assert host.wait_query()


def test_ingest_retries_once_then_interrupts_without_item_failure(host: ModelHost) -> None:
    from mailmgr.app.model_host.adapters import _call

    with pytest.raises(JobInterrupted) as stopped:
        _call(host, "ingest", "crash")
    assert stopped.value.reason == "model_process_lost"
    assert len(host._deaths) == 2


def test_process_loss_rolls_back_job_batch_without_counting_failure(host: ModelHost, tmp_path: Path) -> None:
    from mailmgr.app.assembly import open_store
    from mailmgr.app.model_host.adapters import _call
    from mailmgr.core.jobs import BatchContext, JobRunner, JobState

    class Handler:
        kind = "model-loss-test"

        def run_batch(self, ctx: BatchContext, cursor: object) -> None:
            ctx.conn.execute("INSERT INTO setting VALUES('rolled_back','true')")
            _call(host, "ingest", "crash")

    store = open_store(tmp_path / "jobs")
    try:
        runner = JobRunner(store, {"model-loss-test": Handler()})
        job = runner.submit("model-loss-test")
        assert runner.run(job) == JobState.PAUSED
        assert store.writer.execute("SELECT 1 FROM setting WHERE key='rolled_back'").fetchone() is None
        assert (
            store.writer.execute("SELECT error FROM job WHERE id=?", (job,)).fetchone()[0]
            == "model_process_lost"
        )
        assert (
            store.writer.execute("SELECT count(*) FROM job_failure WHERE job_id=?", (job,)).fetchone()[0] == 0
        )
    finally:
        store.close()


@pytest.mark.slow
@pytest.mark.timing
def test_query_not_ready_is_bounded_and_lost_is_not_ready(tmp_path: Path) -> None:
    model = ModelHost(tmp_path, factory=FakeBackend, options={"warmup_delay": 4})
    try:
        embedding = RemoteEmbedding(model)
        model.start()
        started = time.monotonic()
        with pytest.raises(EmbeddingNotReady):
            embedding.encode_query("준비 전")
        assert time.monotonic() - started < 2.3
        assert model.wait_query(5)
        assert len(embedding.encode_query("준비됨")) == 1024
        model.close()
        with pytest.raises(EmbeddingNotReady):
            embedding.encode_query("끝남")
    finally:
        model.close()


def test_expired_readiness_budget_still_uses_prepared_embedding(host: ModelHost) -> None:
    from mailmgr.core.embedding.readiness import query_readiness_budget

    with query_readiness_budget(0):
        assert len(RemoteEmbedding(host).encode_query("이미 준비됨")) == 1024


def test_warmup_adopts_child_started_early_by_first_search(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mailmgr.app.assembly import open_store
    from mailmgr.app.config import Settings
    from mailmgr.app.search_runtime import SearchRuntime

    model = ModelHost(tmp_path, factory=FakeBackend, options={"cold_query": True})
    model.call("echo", "early search")
    assert not model.wait_query(0.01)
    monkeypatch.setattr("mailmgr.app.search_runtime.ModelHost", lambda _: model)
    monkeypatch.setattr("mailmgr.app.build.models.cached_model", lambda _: True)
    store = open_store(tmp_path)
    with store.batch() as conn:
        conn.execute("INSERT INTO setting VALUES('embedding.model','\"fake\"')")
    runtime = SearchRuntime(Settings(data_dir=tmp_path))
    try:
        runtime.start_warmup()
        wait_until(lambda: runtime.embedding.query_ready)
        assert runtime.warmup_status()["embedding"] == "ready"
    finally:
        runtime.close()
        store.close()


def test_caches_and_batch_preserve_results(host: ModelHost) -> None:
    embedding, tokenizer = RemoteEmbedding(host), RemoteTokenizer(host)
    assert embedding.count_tokens_batch(["a b", "a", "a b"]) == [2, 1, 2]
    assert embedding.count_tokens("a b") == 2
    assert tokenizer.analyze_batch(["가 나", "다"]) == [[("가", "NNG"), ("나", "NNG")], [("다", "NNG")]]
    first = tokenizer.analyze("가 나")
    first.clear()
    assert tokenizer("가 나") == "가 나"
    calls = host.call("calls")
    assert calls.count("embedding.count_tokens_batch") == 1
    assert calls.count("tokenizer.analyze_batch") == 1
    assert "tokenizer.analyze" not in calls
    for n in range(2050):
        embedding._counts.put((embedding.model_name, str(n)), n)
    assert len(embedding._counts._values) == 2048


def test_model_log_redacts_stdout_stderr_and_exception(host: ModelHost, tmp_path: Path) -> None:
    private_text = "private-mail-and-query-DO-NOT-LOG"
    with pytest.raises(ModelOperationError):
        host.call("print_secret", private_text)
    host.close()
    log = (tmp_path / "logs/model.log").read_text(encoding="utf-8")
    assert private_text not in log
    events = [json.loads(line)["event"] for line in log.splitlines()]
    assert {"model_stdout", "model_stderr", "model_operation_failed"} <= set(events)


def test_gpu_unload_restarts_if_memory_does_not_fall(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("mailmgr.app.gpu.gpu_memory", lambda *args, **kwargs: (4.0, 1.0))
    model = ModelHost(tmp_path, factory=FakeBackend, options={"gpu_loaded": True}, gpu_release_seconds=0.15)
    try:
        model.call("echo", "ready")
        assert model.wait_query()
        pid = model.pid
        model.unload_gpu("embedding")
        assert model.pid is not None and model.pid != pid
        assert not model._deaths  # 의도한 GPU 회수 재시작은 장애 세 번 제한에 넣지 않는다.
    finally:
        model.close()


def test_gpu_memory_adds_server_and_model_pids(monkeypatch: pytest.MonkeyPatch) -> None:
    from mailmgr.app import gpu

    monkeypatch.setattr(
        gpu, "_smi", lambda query: "4096\n" if "memory.free" in query else "111, 1024\n222, 512\n333, 2048\n"
    )
    assert gpu.gpu_memory({111, 222}) == (4.0, 1.5)


def test_wddm_uses_child_allocator_measurement_without_importing_torch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mailmgr.app import gpu

    monkeypatch.delitem(sys.modules, "torch", raising=False)
    monkeypatch.setattr(gpu, "_smi", lambda query: "4096\n" if "memory.free" in query else "111, N/A\n")
    assert gpu.gpu_memory({111}, reserved_gb=1.25) == (4.0, 1.25)
    assert "torch" not in sys.modules


def suspend(pid: int) -> None:
    if sys.platform == "win32":
        handle = ctypes.windll.kernel32.OpenProcess(0x0800, False, pid)
        assert handle
        try:
            assert ctypes.windll.ntdll.NtSuspendProcess(handle) == 0
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    else:
        os.kill(pid, signal.SIGSTOP)


@pytest.mark.timing
def test_heartbeat_kills_unresponsive_child_and_restarts(tmp_path: Path) -> None:
    model = ModelHost(tmp_path, factory=FakeBackend, heartbeat_interval=0.1, unresponsive_seconds=5)
    try:
        model.call("echo", "ready")
        model.unresponsive_seconds = 0.4
        pid = model.pid
        assert pid is not None
        suspend(pid)
        wait_until(lambda: model.pid is not None and model.pid != pid)
        # 0.4초 기준은 멈춘 자식에만 쓴다. 새 자식은 시험 전체 부하에서 시작만 0.4초를 넘길 수 있다.
        model.unresponsive_seconds = 5
        assert model.call("echo", "restarted") == "restarted"
    finally:
        model.close()


@pytest.mark.timing
@pytest.mark.skipif(sys.platform != "win32", reason="Windows 작업 개체")
def test_parent_force_exit_kills_child(tmp_path: Path) -> None:
    import win32api
    import win32con
    import win32event

    parent = subprocess.Popen(
        [sys.executable, str(Path(__file__).with_name("model_host_support.py")), "parent", str(tmp_path)]
    )
    child = None
    try:
        wait_until(lambda: (tmp_path / "child.json").is_file(), 15)
        pid = json.loads((tmp_path / "child.json").read_text(encoding="utf-8"))["pid"]
        child = win32api.OpenProcess(win32con.SYNCHRONIZE, False, pid)
        parent.kill()
        parent.wait(timeout=3)
        assert win32event.WaitForSingleObject(child, 3000) == win32event.WAIT_OBJECT_0
    finally:
        if parent.poll() is None:
            parent.kill()
            parent.wait(timeout=3)
        if child is not None:
            child.Close()


@pytest.mark.slow
def test_create_app_search_and_index_do_not_import_model_libraries(tmp_path: Path) -> None:
    result = subprocess.run(
        [sys.executable, str(Path(__file__).with_name("model_host_support.py")), "server", str(tmp_path)],
        capture_output=True,
        text=True,
        timeout=45,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert '"prohibited_imports": []' in result.stdout
