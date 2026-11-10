"""샘플 사본 전용 처리량 측정. 본문·질문·cProfile 원시 인자는 출력하지 않는다.

uv run python poc/profile_index_throughput.py --mode batch
출력된 scratch를 --scratch로 지정해 --mode cache 또는 --mode markdown을 이어 실행한다.
markdown은 --baseline-ref(기본 9d64677)의 원본 작성기와 현재 작성기를 번갈아 비교한다.
"""

from __future__ import annotations

import argparse
import cProfile
import hashlib
import importlib.util
import json
import math
import os
import pstats
import shutil
import subprocess
import sys
import tempfile
import time
from functools import lru_cache
from pathlib import Path

os.environ["HF_HUB_OFFLINE"] = "1"
os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"

import torch

from mailmgr.app.assembly import handlers, open_store, pin_embedding
from mailmgr.app.config import Settings
from mailmgr.app.search_runtime import SearchRuntime
from mailmgr.core.embedding import LocalEmbedding
from mailmgr.core.embedding import model as embedding_module
from mailmgr.core.jobs import GpuLease, JobRunner, JobState
from mailmgr.features.ingestion.okf import OkfRenderJob
from mailmgr.features.ingestion.pst_job import PST_CAPTURE, PstCaptureJob, register_pst
from mailmgr.features.search.adapters.kiwi import default_tokenizer
from mailmgr.features.search.service import IndexJob, clear_index
from mailmgr.features.triage.service import set_override


class MeasuredEmbedding(LocalEmbedding):
    def __init__(self):
        super().__init__()
        self.batches = []
        self.vectors = []
        self.load_seconds = 0

    def _load(self):
        if self._model is not None:
            return self._model
        start = time.perf_counter()
        model = super()._load()
        torch.cuda.synchronize()
        self.load_seconds += time.perf_counter() - start
        return model

    def encode_documents(self, texts):
        start = time.perf_counter()
        result = super().encode_documents(texts)
        torch.cuda.synchronize()
        self.batches.append({"texts": len(texts), "seconds": time.perf_counter() - start})
        self.vectors.extend(result)
        return result


def profiled(call):
    profiler = cProfile.Profile()
    start = time.perf_counter()
    result = profiler.runcall(call)
    seconds = time.perf_counter() - start
    # 파일명·함수명·호출 횟수·시간만 남긴다. 메일 내용은 저장하지 않는다.
    stats = pstats.Stats(profiler).stats
    top = sorted(stats.items(), key=lambda item: item[1][3], reverse=True)[:25]
    return (
        result,
        seconds,
        [
            {
                "function": f"{Path(key[0]).name}:{key[1]}:{key[2]}",
                "calls": value[1],
                "self": value[2],
                "cumulative": value[3],
            }
            for key, value in top
        ],
    )


def markdown_hashes(root):
    return {
        p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() for p in root.rglob("*.md")
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--scratch", type=Path)
    parser.add_argument("--mode", choices=("batch", "cache", "markdown"), default="batch")
    parser.add_argument("--baseline-ref", default="9d64677")
    args = parser.parse_args()
    scratch = args.scratch or Path(tempfile.mkdtemp(prefix="mailmgr-index-profile-"))
    marker = scratch / ".mailmgr-index-profile"
    if args.scratch and not marker.is_file():
        parser.error("--scratch는 이 스크립트가 만든 측정 폴더만 지정할 수 있습니다")
    marker.touch()
    run_tag = time.time_ns()
    print(json.dumps({"scratch": str(scratch)}), flush=True)
    release = Path(__file__).resolve().parents[1] / "pst_sample/2026-11-08_v1.0.0"
    copied = scratch / "release"
    if not copied.exists():
        shutil.copytree(release, copied)
    store = open_store(scratch / "data")
    runtime = SearchRuntime(Settings(data_dir=store.data_dir))
    capture = PstCaptureJob(store.blobs)
    jobs = dict(handlers(store, runtime.settings, None, runtime))
    jobs[PST_CAPTURE] = capture
    runner = JobRunner(store, jobs)

    def run(kind, payload=None, runner=runner):
        jid = runner.submit(kind, payload or {})
        assert runner.run(jid) == JobState.DONE, runner._load(jid)["error"]

    if not store.writer.execute("SELECT 1 FROM mail LIMIT 1").fetchone():
        with store.batch() as conn:
            source = register_pst(conn, next(copied.glob("*.pst")))
        for kind in (PST_CAPTURE, "ingestion.normalize"):
            run(kind, {"source_id": source} if kind == PST_CAPTURE else {})
        capture.close()
        with store.batch() as conn:
            for row in conn.execute("SELECT id FROM mail").fetchall():
                set_override(conn, row[0], "indexed")
        run("attachments.extract")
    report = {"mails": store.writer.execute("SELECT count(*) FROM mail").fetchone()[0], "trials": []}
    embedding = MeasuredEmbedding()
    baseline_vectors = baseline_fts = None
    trials = [(16, False), (32, False), (16, False), (32, False)]
    if args.mode == "cache":
        trials = [(16, False), (16, True), (16, False), (16, True)]
    if args.mode == "markdown":
        trials = []
    for batch_size, cached in trials:
        with store.batch() as conn:
            clear_index(conn)
        default_tokenizer.cache_clear()
        tokenizer = default_tokenizer()
        if cached:
            original = tokenizer._analyze_positions

            @lru_cache(maxsize=2048)
            def positions(text):
                return tuple(original(text))

            tokenizer._analyze_positions = lambda text: (
                list(positions(text)) if len(text) <= 20000 else original(text)
            )
        embedding._token_counts.clear()
        embedding.batches = []
        embedding.vectors = []
        embedding.load_seconds = 0
        embedding_module.BATCH_SIZE = batch_size
        torch.cuda.reset_peak_memory_stats()
        index = IndexJob(
            embedding, lambda *_: "indexed", pin_embedding, GpuLease({"embedding": lambda: None})
        )
        index_runner = JobRunner(store, {"search.index": index})
        _, elapsed, profile = profiled(lambda: run("search.index", runner=index_runner))
        store.writer.execute(
            "CREATE VIRTUAL TABLE IF NOT EXISTS profile_fts USING fts5vocab(mail_fts, instance)"
        )
        # contentless FTS도 토큰·행·칸·위치를 비교할 수 있다.
        fts = [
            tuple(row)
            for row in store.writer.execute("SELECT * FROM profile_fts ORDER BY term,doc,col,offset")
        ]
        if baseline_vectors is None:
            baseline_vectors, baseline_fts = embedding.vectors, fts
        cosine = min(
            sum(a * b for a, b in zip(x, y)) / math.sqrt(sum(a * a for a in x) * sum(b * b for b in y))
            for x, y in zip(baseline_vectors, embedding.vectors, strict=True)
        )
        trial = {
            "batch_size": batch_size,
            "kiwi_cache": cached,
            "seconds": elapsed,
            "load_seconds": embedding.load_seconds,
            "without_load_seconds": elapsed - embedding.load_seconds,
            "batches": embedding.batches,
            "profile": profile,
            "allocated_mib": torch.cuda.max_memory_allocated() / 2**20,
            "reserved_mib": torch.cuda.max_memory_reserved() / 2**20,
            "fts_equal": fts == baseline_fts,
            "fts_positions": len(fts),
            "vectors": len(embedding.vectors),
            "minimum_cosine": cosine,
        }
        report["trials"].append(trial)
        if cached:
            trial["cache"] = positions.cache_info()._asdict()
        print(json.dumps({k: v for k, v in trial.items() if k != "profile"}), flush=True)
        (scratch / f"report-{args.mode}.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    embedding.unload()
    baseline_md = None
    markdown_jobs = [("current", OkfRenderJob)] * 2
    if args.mode == "markdown":
        baseline_path = scratch / "okf_baseline.py"
        source = subprocess.run(
            ["git", "show", f"{args.baseline_ref}:src/mailmgr/features/ingestion/okf.py"],
            check=True,
            capture_output=True,
            encoding="utf-8",
        ).stdout
        baseline_path.write_text(source, encoding="utf-8")
        spec = importlib.util.spec_from_file_location("_profile_okf_baseline", baseline_path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        markdown_jobs = [("baseline", module.OkfRenderJob), ("current", OkfRenderJob)] * 2
    for number, (variant, job_class) in enumerate(markdown_jobs):
        with store.batch() as conn:
            conn.execute("DELETE FROM event_cursor WHERE subscriber='ingestion.okf'")
        # OkfWriter의 blobs 상대 경로를 실제 저장소에 맞춘다.
        root = store.data_dir / f"okf-profile-{run_tag}-{args.mode}-{number}"
        okf = JobRunner(
            store,
            {
                "ingestion.okf_render": job_class(
                    root, lambda *_: "indexed", jobs["ingestion.okf_render"].blob_text
                )
            },
        )
        _, elapsed, profile = profiled(lambda: run("ingestion.okf_render", runner=okf))
        hashes = markdown_hashes(root)
        if baseline_md is None:
            baseline_md = hashes
        report.setdefault("markdown", []).append(
            {
                "variant": variant,
                "seconds": elapsed,
                "files": len(hashes),
                "bytes_equal": baseline_md == hashes,
                "profile": profile,
            }
        )
        print(json.dumps(report["markdown"][-1]), flush=True)
    (scratch / f"report-{args.mode}.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    runtime.close()
    store.close()


if __name__ == "__main__":
    main()
