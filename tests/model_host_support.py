"""spawn 시험용 로컬 가짜 백엔드와 별도 부모 프로세스 진입점."""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any


class FakeBackend:
    def __init__(self, options: dict[str, Any]) -> None:
        self.options = options
        self.ready = False
        self.calls: list[str] = []

    def warmup(self, event: Callable[[dict[str, Any]], None]) -> None:
        time.sleep(self.options.get("warmup_delay", 0))
        self.ready = not self.options.get("cold_query", False)
        event({"warmup": "ready", **self.status()})

    def status(self) -> dict[str, Any]:
        return {
            "query_ready": self.ready,
            "tokenizer_ready": True,
            "kiwi_ready": True,
            "embedding_loaded": self.options.get("gpu_loaded", False),
        }

    def execute(self, operation: str, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
        self.calls.append(operation)
        if operation == "embedding.preload_query":
            self.ready = True
        if operation == "sleep":
            time.sleep(args[0])
            return args[1]
        if operation == "calls":
            return list(self.calls)
        if operation == "crash":
            os._exit(7)
        if operation == "echo":
            return args[0]
        if operation == "print_secret":
            print(args[0])
            print(args[0], file=sys.stderr)
            os.write(2, args[0].encode())
            raise ValueError(args[0])
        if operation == "embedding.encode_query":
            return [1.0, *([0.0] * 1023)]
        if operation == "embedding.encode_documents":
            return [[1.0, *([0.0] * 1023)] for _ in args[0]]
        if operation == "embedding.count_tokens_batch":
            return [len(text.split()) for text in args[0]]
        if operation == "tokenizer.analyze":
            return [(word, "NNG") for word in args[0].split()]
        if operation == "tokenizer.analyze_batch":
            return [[(word, "NNG") for word in text.split()] for text in args[0]]
        if operation == "tokenizer.gram_phrases":
            return []
        return None


class SlowKiwiBackend(FakeBackend):
    """Kiwi와 CPU 가중치가 따로 준비되는 시작·재시작을 재현한다."""

    def __init__(self, options: dict[str, Any]) -> None:
        super().__init__(options)
        self.kiwi = threading.Event()
        self.tokens = threading.Event()

    def warmup(self, event: Callable[[dict[str, Any]], None]) -> None:
        time.sleep(self.options.get("kiwi_delay", 1.5))
        self.kiwi.set()
        event(self.status())
        time.sleep(self.options.get("query_delay", 4))
        self.ready = True
        self.tokens.set()
        event({"warmup": "ready", **self.status()})

    def status(self) -> dict[str, Any]:
        return {
            **super().status(),
            "kiwi_ready": self.kiwi.is_set(),
            "tokenizer_ready": self.tokens.is_set(),
        }

    def execute(self, operation: str, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
        if operation.startswith("tokenizer."):
            assert self.kiwi.wait(10)
        if operation == "embedding.count_tokens_batch":
            assert self.tokens.wait(10)
        return super().execute(operation, args, kwargs)


def parent_probe(directory: Path) -> None:
    from mailmgr.app.model_host import ModelHost

    host = ModelHost(directory, factory=FakeBackend)
    host.call("echo", "started")
    (directory / "child.json").write_text(json.dumps({"pid": host.pid}), encoding="utf-8")
    while True:
        time.sleep(1)


def server_probe(directory: Path) -> None:
    from unittest.mock import patch

    from fastapi.testclient import TestClient

    from mailmgr.app.assembly import handlers, open_store
    from mailmgr.app.config import Settings
    from mailmgr.app.model_host import ModelHost
    from mailmgr.app.server import create_app
    from mailmgr.core.jobs import JobRunner, JobState
    from mailmgr.features.search.service import INDEX
    from mailmgr.features.triage.service import set_override

    settings = Settings(data_dir=directory, config_dir=directory / "config")
    os.environ["MAILMGR_CONFIG_DIR"] = str(settings.config_dir)
    store = open_store(directory, settings.config_dir)
    with store.batch() as conn:
        conn.execute("INSERT INTO mail(id,subject,created_at) VALUES(1,'예산 프로젝트','2026-01-01')")
        conn.execute(
            "INSERT INTO mail_body(mail_id,body_source,new_body_md,signature_md,normalizer_version)"
            " VALUES(1,'plain','예산 프로젝트 검토 결과를 공유합니다 일정과 예산을 확인하세요','',1)"
        )
        set_override(conn, 1, "indexed")
        conn.execute("INSERT INTO setting VALUES('embedding.model','\"fake\"')")

    def fake_host(path: Path) -> ModelHost:
        return ModelHost(path, factory=FakeBackend)

    with (
        patch("mailmgr.app.search_runtime.ModelHost", fake_host),
        patch("mailmgr.app.build.models.cached_model", return_value=True),
        patch("mailmgr.app.search_runtime.GpuMonitor.check", return_value=None),
        TestClient(create_app(settings), base_url="http://127.0.0.1:8765") as client,
    ):
        runtime = client.app.state.worker.runtime
        jobs = handlers(store, settings, None, runtime)
        runner = JobRunner(store, jobs)
        job = runner.submit(INDEX)
        assert runner.run(job) == JobState.DONE
        result = client.post("/api/search", json={"question": "예산"})
        assert result.status_code == 200, result.text
        assert result.json()["mail_ids"] == [1], result.text
        assert client.get("/api/health").status_code == 200
    store.close()
    prohibited = {"torch", "transformers", "sentence_transformers", "kiwipiepy"} & sys.modules.keys()
    assert not prohibited, prohibited
    print(json.dumps({"indexed": 1, "found": 1, "prohibited_imports": sorted(prohibited)}))


if __name__ == "__main__":
    {"parent": parent_probe, "server": server_probe}[sys.argv[1]](Path(sys.argv[2]))
