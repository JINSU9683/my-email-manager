"""실행: MAILMGR_TEST_SCALE=1 MAILMGR_SCALE_COUNT=50000 uv run pytest tests/perf -s.

MAILMGR_SCALE_RESULT로 JSON 결과 경로를 지정한다(미지정 시 pytest tmp 안).
MAILMGR_SCALE_PREPARED는 앞서 만든 tmp 합성 저장소에서 1시간 빌드 이후만 다시 잰다.
LLM·Outlook·임베딩 외부 호출은 없고, Kiwi·SQLite·파일 출력은 실제 구현이다.
MAILMGR_TEST_EMBED=1을 함께 주면 캐시된 KURE로 1,000조각도 측정한다.
"""

from __future__ import annotations

import ctypes
import json
import os
import sys
import tempfile
import threading
import time
from collections.abc import Sequence
from contextlib import contextmanager
from pathlib import Path

import pytest

from mailmgr.app.assembly import handlers, open_store, pin_embedding
from mailmgr.app.build import runs
from mailmgr.app.build.worker import BuildWorker, enqueue
from mailmgr.app.config import Settings
from mailmgr.core.embedding import LocalEmbedding
from mailmgr.core.jobs import GpuLease, JobRunner, JobState
from mailmgr.core.store import Store
from mailmgr.features.ingestion.com_job import COM_CAPTURE, ComCaptureJob, register_outlook
from mailmgr.features.search.service import INDEX, IndexJob
from mailmgr.features.triage.service import TRIAGE, TriageJob, current_state

from .synthetic import INBOX, SyntheticMailbox

pytestmark = pytest.mark.skipif(
    os.environ.get("MAILMGR_TEST_SCALE") != "1", reason="대용량 측정은 MAILMGR_TEST_SCALE=1일 때만"
)


class FakeEmbedding:
    model_name = "scale-fake-1024"
    dimension = 1024

    def __init__(self) -> None:
        self.encoded = 0

    def count_tokens(self, text: str) -> int:
        return max(1, len(text) // 2)

    def encode_documents(self, texts: Sequence[str]) -> list[list[float]]:
        self.encoded += len(texts)
        return [[1.0, *([0.0] * 1023)] for _ in texts]

    def encode_query(self, text: str) -> list[float]:
        return self.encode_documents([text])[0]

    def unload(self) -> None:
        pass


def rss_bytes() -> int:
    if sys.platform == "win32":
        from ctypes import wintypes

        class Counters(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD),
                ("PageFaultCount", wintypes.DWORD),
                *[
                    (name, ctypes.c_size_t)
                    for name in (
                        "PeakWorkingSetSize",
                        "WorkingSetSize",
                        "QuotaPeakPagedPoolUsage",
                        "QuotaPagedPoolUsage",
                        "QuotaPeakNonPagedPoolUsage",
                        "QuotaNonPagedPoolUsage",
                        "PagefileUsage",
                        "PeakPagefileUsage",
                    )
                ],
            ]

        counters = Counters()
        counters.cb = ctypes.sizeof(counters)
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.GetCurrentProcess.restype = wintypes.HANDLE
        psapi = ctypes.WinDLL("psapi", use_last_error=True)
        psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD]
        if not psapi.GetProcessMemoryInfo(kernel.GetCurrentProcess(), ctypes.byref(counters), counters.cb):
            raise ctypes.WinError(ctypes.get_last_error())
        return int(counters.WorkingSetSize)
    return int(Path("/proc/self/statm").read_text().split()[1]) * os.sysconf("SC_PAGE_SIZE")


class Measurements:
    def __init__(self, store: Store, result_path: Path, count: int) -> None:
        self.store, self.result_path = store, result_path
        self.result: dict = {"count": count, "seed": 20261109, "stages": [], "platform": sys.platform}

    @contextmanager
    def stage(self, name: str):
        stop = threading.Event()
        peak = [rss_bytes()]

        def sample() -> None:
            while not stop.wait(0.01):
                peak[0] = max(peak[0], rss_bytes())

        thread = threading.Thread(target=sample, daemon=True)
        thread.start()
        started = time.perf_counter()
        try:
            yield
        finally:
            elapsed = time.perf_counter() - started
            peak[0] = max(peak[0], rss_bytes())
            stop.set()
            thread.join()
            self.store.writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            row = {
                "stage": name,
                "seconds": elapsed,
                "peak_rss_mib": peak[0] / 2**20,
                "db_mib": self.store.db_path.stat().st_size / 2**20,
            }
            self.result["stages"].append(row)
            self.result_path.parent.mkdir(parents=True, exist_ok=True)
            self.result_path.write_text(
                json.dumps(self.result, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            print(json.dumps(row, ensure_ascii=False), flush=True)


@pytest.mark.timing
def test_synthetic_scale(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    count = int(os.environ.get("MAILMGR_SCALE_COUNT", "50000"))
    assert count > 0
    prepared = os.environ.get("MAILMGR_SCALE_PREPARED")
    data_dir = Path(prepared).resolve() if prepared else tmp_path / "scale"
    if prepared:
        assert data_dir.is_relative_to(Path(tempfile.gettempdir()).resolve())
        assert (data_dir / "mail.db").is_file()
    settings = Settings(data_dir=data_dir)
    store = open_store(settings.data_dir)
    if prepared:
        assert store.writer.execute("SELECT COUNT(*) FROM mail").fetchone()[0] == count
        assert (
            store.writer.execute(
                "SELECT COUNT(*) FROM mail WHERE internet_message_id LIKE '<scale-%@example.test>'"
            ).fetchone()[0]
            == count
        )
        assert (
            store.writer.execute(
                "SELECT COUNT(*) FROM source WHERE kind='outlook' AND store_record_key='scale-store'"
            ).fetchone()[0]
            == 1
        )
    box = SyntheticMailbox(count)
    embedding = FakeEmbedding()
    llm_calls = []

    def classify(*_):
        llm_calls.append(1)
        return '{"state":"indexed","confidence":0.99,"reason":"합성 업무 메일"}', None

    def factory(store, settings):
        jobs = dict(handlers(store, settings, None))
        jobs[TRIAGE] = TriageJob(classify)
        jobs[INDEX] = IndexJob(
            embedding, current_state, pin_embedding, GpuLease({"embedding": embedding.unload})
        )
        jobs[COM_CAPTURE] = ComCaptureJob(
            store.blobs, lambda: (box, lambda: None), pause=0, now=lambda: box.now
        )
        return jobs

    class Session:
        def mailbox(self):
            return box

        def close(self):
            pass

    monkeypatch.setattr(runs, "connect_outlook", lambda _: Session())
    with store.batch() as conn:
        source_id = register_outlook(conn, box, [INBOX])
    result = Path(os.environ.get("MAILMGR_SCALE_RESULT", str(tmp_path / "scale.json")))
    measures = Measurements(store, result, count)
    measures.result["prepared"] = bool(prepared)

    def run_job(name: str, params: dict | None = None) -> None:
        runner = JobRunner(store, factory(store, settings))
        jid = runner.submit(name, params or {})
        assert runner.run(jid) == JobState.DONE, dict(
            store.writer.execute("SELECT * FROM job WHERE id=?", (jid,)).fetchone()
        )
        assert (
            store.writer.execute(
                "SELECT COUNT(*) FROM job_failure WHERE job_id=? AND resolved=0", (jid,)
            ).fetchone()[0]
            == 0
        )

    try:
        if not prepared:
            with measures.stage("capture"):
                run_job(COM_CAPTURE, {"source_id": source_id, "mode": "full", "fetch_limit": count})
            assert box.fetched == count
            with measures.stage("com_full_known"):
                run_job(COM_CAPTURE, {"source_id": source_id, "mode": "full"})
            assert box.fetched == count
            for name in (
                "ingestion.normalize",
                TRIAGE,
                "attachments.extract",
                "interpretation.mails",
                "ingestion.okf_render",
                INDEX,
            ):
                with measures.stage(name):
                    run_job(name)
        assert list((settings.data_dir / "okf/threads").glob("????-??.md"))
        measures.result["chunks"] = store.writer.execute("SELECT COUNT(*) FROM index_chunk").fetchone()[0]
        measures.result["fake_triage_calls"] = len(llm_calls)
        measures.result["triage_methods"] = [
            dict(r)
            for r in store.writer.execute(
                "SELECT decided_by, COUNT(*) AS count FROM triage_result GROUP BY decided_by"
            )
        ]
        measures.result["normalized_mail_count"] = store.writer.execute(
            "SELECT COUNT(*) FROM mail_body"
        ).fetchone()[0]
        measures.result["mean_body_chars"] = store.writer.execute(
            "SELECT AVG(length(new_body_md)) FROM mail_body"
        ).fetchone()[0]
        worker = BuildWorker(settings, factory=factory)

        def hourly() -> None:
            bid = enqueue(store, "hourly")
            assert worker.run_next(store)
            assert store.writer.execute("SELECT state FROM build WHERE id=?", (bid,)).fetchone()[0] == "done"

        encoded, listed = embedding.encoded, box.listed
        with measures.stage("hourly_unchanged"):
            hourly()
        if count >= 50000:
            assert measures.result["stages"][-1]["seconds"] < 60, "변경 없는 1시간 빌드가 1분을 넘었다"
        assert embedding.encoded == encoded
        assert box.listed == listed
        box.count += 50
        with measures.stage("com_incremental_50"):
            run_job(COM_CAPTURE, {"source_id": source_id})
        assert box.fetched == (0 if prepared else count) + 50
        with measures.stage("hourly_process_50"):
            hourly()
        with store.batch() as conn:
            conn.execute("INSERT OR IGNORE INTO search_keyword_rebuild VALUES (1)")
        with measures.stage("keyword_delete_all"):
            run_job(INDEX)
        assert store.writer.execute("SELECT COUNT(*) FROM search_keyword_rebuild").fetchone()[0] == 0
        if os.environ.get("MAILMGR_TEST_EMBED") == "1":
            monkeypatch.setenv("HF_HUB_OFFLINE", "1")
            monkeypatch.setenv("TRANSFORMERS_OFFLINE", "1")
            real = LocalEmbedding()
            texts = [
                "설비 점검과 구매 일정 검토\n" + box.message(n).bag.subject() + "\n" + TAIL
                for n in range(1000)
            ]
            with measures.stage("kure_load_warmup"):
                real.encode_documents(texts[:16])
            with measures.stage("kure_1000_chunks"):
                vectors = real.encode_documents(texts)
            assert len(vectors) == 1000
            seconds = measures.result["stages"][-1]["seconds"]
            measures.result["kure_chunks_per_second"] = 1000 / seconds
            measures.result["kure_estimated_50000_seconds"] = (
                seconds * measures.result["chunks"] / 1000 * 50000 / count
            )
            real.unload()
        result.write_text(json.dumps(measures.result, ensure_ascii=False, indent=2), encoding="utf-8")
    finally:
        store.close()


TAIL = (
    "안전 점검 결과를 공유합니다. 절연저항과 진동값은 기준 이내입니다. 담당 부서 검토와 회신을 부탁드립니다. "
    * 12
)
