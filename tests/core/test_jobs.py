from __future__ import annotations

import logging
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Any

import pytest

from mailmgr.core.jobs import AlreadyRunningError, BatchContext, BatchResult, JobRunner, JobState, RunLock
from mailmgr.core.store import CORE_MIGRATIONS, Migration, Store

ITEMS = Migration("test", 1, "CREATE TABLE item (n INTEGER PRIMARY KEY);")


class CountHandler:
    """0..total-1 을 묶음 크기만큼 item 표에 넣는다. bad에 든 번호는 예외를 낸다."""

    kind = "count"

    def __init__(self, total: int, size: int, bad: frozenset[int] = frozenset()) -> None:
        self.total, self.size, self.bad = total, size, bad
        self.calls = 0

    def run_batch(self, ctx: BatchContext, cursor: Any | None) -> BatchResult:
        self.calls += 1
        start = cursor or 0
        end = min(start + self.size, self.total)
        for n in range(start, end):
            ctx.isolate("count", str(n), lambda n=n: self._one(ctx, n))
        return BatchResult(cursor=end, processed=end - start, done=end >= self.total, total=self.total)

    def _one(self, ctx: BatchContext, n: int) -> None:
        ctx.conn.execute("INSERT INTO item VALUES (?)", (n,))
        if n in self.bad:
            raise ValueError(f"손상된 항목 {n}")


@pytest.fixture
def store(tmp_path: Path) -> Store:
    s = Store(tmp_path)
    s.migrate([*CORE_MIGRATIONS, ITEMS])
    return s


def items(store: Store) -> list[int]:
    return [r["n"] for r in store.writer.execute("SELECT n FROM item ORDER BY n")]


def test_runs_to_completion(store: Store) -> None:
    runner = JobRunner(store, {"count": CountHandler(total=10, size=3)})
    job = runner.submit("count")
    assert runner.run(job) == JobState.DONE
    assert items(store) == list(range(10))
    row = store.writer.execute("SELECT * FROM job WHERE id = ?", (job,)).fetchone()
    assert (row["progress_done"], row["progress_total"]) == (10, 10)
    assert row["finished_at"] is not None


def test_remaining_updates_total_after_batch_and_overrides_total(store: Store) -> None:
    class Growing:
        kind = "growing"

        def run_batch(self, ctx: BatchContext, cursor: Any | None) -> BatchResult:
            remaining = [3, 5, 0][cursor or 0]
            return BatchResult((cursor or 0) + 1, 2, remaining == 0, total=99, remaining=remaining)

    runner = JobRunner(store, {"growing": Growing()})
    jid = runner.submit("growing")
    for done, total in [(2, 5), (4, 9), (6, 6)]:
        runner.run(jid, max_batches=1)
        row = runner._load(jid)
        assert (row["progress_done"], row["progress_total"]) == (done, total)


def test_failed_item_is_isolated(store: Store) -> None:
    runner = JobRunner(store, {"count": CountHandler(total=6, size=4, bad=frozenset({2}))})
    job = runner.submit("count")
    assert runner.run(job) == JobState.DONE
    assert items(store) == [0, 1, 3, 4, 5]  # 2의 쓰기만 되돌려짐
    failures = store.writer.execute("SELECT item_ref, error FROM job_failure").fetchall()
    assert [(f["item_ref"], "손상된 항목 2" in f["error"]) for f in failures] == [("2", True)]


def test_resume_after_stop_does_not_redo(store: Store) -> None:
    handler = CountHandler(total=10, size=3)
    runner = JobRunner(store, {"count": handler})
    job = runner.submit("count")
    assert runner.run(job, max_batches=2) == JobState.RUNNING
    assert items(store) == list(range(6))
    # 새 실행기(앱 재시작)로 이어 하기
    assert JobRunner(store, {"count": handler}).run(job) == JobState.DONE
    assert items(store) == list(range(10))


def test_pause_request_stops_at_batch_boundary_and_run_resumes(store: Store) -> None:
    """일시정지 요청은 다음 묶음 경계에서 멈추고, 다시 run()하면 저장된 위치부터 재개한다."""
    inner = CountHandler(total=9, size=3)

    class PausingHandler:
        kind = "count"

        def run_batch(self, ctx: BatchContext, cursor: Any | None) -> BatchResult:
            result = inner.run_batch(ctx, cursor)
            if (cursor or 0) == 3:  # 두 번째 묶음 처리 중에 다른 스레드가 일시정지를 요청한 상황
                ctx.conn.execute("UPDATE job SET pause_requested = 1 WHERE id = ?", (ctx.job_id,))
            return result

    runner = JobRunner(store, {"count": PausingHandler()})
    job = runner.submit("count")
    assert runner.run(job) == JobState.PAUSED
    assert items(store) == list(range(6))
    assert runner._load(job)["state"] == JobState.PAUSED
    assert JobRunner(store, {"count": CountHandler(total=9, size=3)}).run(job) == JobState.DONE
    assert items(store) == list(range(9))


def test_request_pause_api(store: Store) -> None:
    runner = JobRunner(store, {"count": CountHandler(total=9, size=3)})
    job = runner.submit("count")
    runner.request_pause(job)
    assert runner._load(job)["pause_requested"] == 1


def test_whole_batch_failure_marks_job_failed_and_keeps_cursor(store: Store) -> None:
    class Broken:
        kind = "count"

        def run_batch(self, ctx: BatchContext, cursor: Any | None) -> BatchResult:
            ctx.conn.execute("INSERT INTO item VALUES (99)")
            raise OSError("PST를 열 수 없음")

    runner = JobRunner(store, {"count": Broken()})
    job = runner.submit("count")
    assert runner.run(job) == JobState.FAILED
    assert items(store) == []
    assert "PST를 열 수 없음" in runner._load(job)["error"]


def test_unknown_kind_rejected(store: Store) -> None:
    with pytest.raises(ValueError):
        JobRunner(store, {}).submit("nope")


def test_process_kill_mid_batch_resumes_without_gaps_or_duplicates(store: Store, tmp_path: Path) -> None:
    """초기 구축 명세 수용 기준: 적재 중 프로세스를 강제로 끝낸 뒤 다시 실행하면 빠짐·중복 없이 이어진다."""
    store.close()
    script = textwrap.dedent(
        f"""
        import os, sys
        sys.path.insert(0, {str(Path(__file__).parent)!r})
        from pathlib import Path
        from test_jobs import CountHandler
        from mailmgr.core.jobs import JobRunner
        from mailmgr.core.store import Store

        class Killer(CountHandler):
            def run_batch(self, ctx, cursor):
                result = super().run_batch(ctx, cursor)
                if (cursor or 0) >= 6:  # 세 번째 묶음을 쓰는 도중(커밋 전) 프로세스를 죽인다
                    os._exit(9)
                return result

        store = Store(Path({str(tmp_path)!r}))
        runner = JobRunner(store, {{"count": Killer(total=12, size=3)}})
        runner.run(runner.submit("count"))
        """
    )
    proc = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, check=False)
    assert proc.returncode == 9, proc.stderr
    store = Store(tmp_path)
    assert items(store) == list(range(6))  # 커밋된 두 묶음만 남음
    job = store.writer.execute("SELECT id FROM job").fetchone()["id"]
    assert JobRunner(store, {"count": CountHandler(total=12, size=3)}).run(job) == JobState.DONE
    assert items(store) == list(range(12))


def test_run_lock_is_exclusive(tmp_path: Path) -> None:
    with RunLock(tmp_path) as first:
        assert first.held
        with pytest.raises(AlreadyRunningError):
            RunLock(tmp_path).acquire()
    with RunLock(tmp_path) as again:  # 풀린 뒤에는 다시 잡을 수 있다
        assert again.held


def test_run_lock_released_when_process_dies(tmp_path: Path) -> None:
    script = (
        "import os, sys; from pathlib import Path; from mailmgr.core.jobs import RunLock;"
        f"RunLock(Path({str(tmp_path)!r})).acquire(); os._exit(0)"
    )
    subprocess.run([sys.executable, "-c", script], check=True)
    with RunLock(tmp_path) as lock:
        assert lock.held


def test_job_writes_are_labelled_with_the_job_kind(
    store: Store, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from mailmgr.core.store import db

    monkeypatch.setattr(db, "SLOW_WRITE_S", 0.0)
    caplog.set_level(logging.WARNING, logger="mailmgr.core.store.db")
    background = Store(store.data_dir, background=True)
    runner = JobRunner(background, {"count": CountHandler(total=3, size=3)})
    job = runner.submit("count")
    caplog.clear()
    assert runner.run(job) == JobState.DONE
    background.close()
    labels = {r.category for r in caplog.records if getattr(r, "safe_event", None) == "slow_write"}  # type: ignore[attr-defined]
    assert labels == {"count"}
