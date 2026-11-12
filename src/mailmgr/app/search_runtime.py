"""서버 요청과 빌드 스레드가 공유하는 검색 모델 및 GPU 임대."""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
from dataclasses import asdict
from datetime import date
from threading import Event, RLock, Thread
from time import monotonic, sleep

from langchain_core.messages import HumanMessage

from mailmgr.app.config import Settings
from mailmgr.app.gpu import GpuMonitor
from mailmgr.core.config import config_store
from mailmgr.core.embedding import LocalEmbedding
from mailmgr.core.jobs import GpuLease
from mailmgr.core.llm import (
    DataClass,
    LlmGateway,
    LlmResult,
    WindowsCredentialStore,
    load_endpoint,
    load_stage,
)
from mailmgr.core.store import Store
from mailmgr.features.interpretation.adapters.ollama import unload_all, warm
from mailmgr.features.search.adapters.kiwi import default_tokenizer
from mailmgr.features.search.adapters.reranker import LocalReranker
from mailmgr.features.search.domain.query import rewrite_context, tuning_summary
from mailmgr.features.search.evaluation import run_evaluation
from mailmgr.features.search.query import SearchService

QUERY_REWRITE_STAGE = "query_rewrite"
RERANKER_SETTING = "search.reranker_model"
# 기본은 끔: 샘플 평가에서 리랭커가 조정한 RRF보다 낫지 않았고 4B는 8GB GPU에서 너무 느렸다.
RERANKER_CHOICES = ("nlpai-lab/KURE-Reranker-nano", "Qwen/Qwen3-Reranker-4B")


class SearchRuntime:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.config = config_store(settings.config_dir)
        self.embedding = LocalEmbedding()
        self.reranker = LocalReranker()
        self._gpu_monitor = GpuMonitor(
            settings.data_dir,
            lambda user: (
                self.embedding.model_name
                if user == "embedding"
                else self.reranker.model_name
                if user == "reranker"
                else None
            ),
            config=self.config,
        )
        self.lease = GpuLease(
            {
                "ollama": self._unload_ollama,
                "embedding": self.embedding.unload,
                "reranker": self.reranker.unload,
            },
            checker=self._gpu_monitor.check,
        )
        self._guard = RLock()
        self._warmup_guard = RLock()
        self._warmup = {"embedding": "pending", "rewrite": "pending"}
        self._warmup_thread: Thread | None = None
        self._closing = Event()

    def warmup_status(self) -> dict[str, object]:
        with self._warmup_guard:
            return {
                "ready": all(
                    value in {"ready", "unconfigured", "external"} for value in self._warmup.values()
                ),
                **self._warmup,
            }

    def start_warmup(self) -> None:
        self._warmup_thread = Thread(target=self._prepare_search, name="mailmgr-search-warmup", daemon=True)
        self._warmup_thread.start()

    def _prepare_search(self) -> None:
        from mailmgr.app.build.models import cached_model

        store = Store(self.settings.data_dir)
        try:
            conn = store.writer
            self.configure(conn)
            configured = conn.execute("SELECT value FROM setting WHERE key='embedding.model'").fetchone()
            tested = conn.execute("SELECT value FROM setting WHERE key='setup.ollama_tested'").fetchone()
            for component in ("embedding", "rewrite"):
                if self._closing.is_set():
                    return
                try:
                    if component == "embedding":
                        state = "unconfigured"
                        if configured:
                            if not cached_model(self.embedding.model_name):
                                state = "not_cached"
                            else:
                                self.embedding.encode_query("검색 준비", prefer_cpu=True)
                                default_tokenizer()("검색 준비")
                                state = "ready"
                    else:
                        stage = load_stage(self.config, QUERY_REWRITE_STAGE)
                        if stage.endpoint != "ollama":
                            state = "external"
                        elif not tested or json.loads(tested[0]) is not True:
                            state = "unconfigured"
                        else:
                            endpoint = load_endpoint(self.config, stage.endpoint)
                            state = "pending"
                            while not self._closing.is_set():
                                with self.lease.query_use(stage.model) as available:
                                    if available:
                                        state = "ready" if warm(endpoint.base_url, stage.model) else "failed"
                                        break
                                self._closing.wait(0.1)
                    with self._warmup_guard:
                        self._warmup[component] = state
                except Exception:
                    with self._warmup_guard:
                        self._warmup[component] = "failed"
                    logging.getLogger(__name__).exception("", extra={"safe_event": "search_warmup_exception"})
        finally:
            store.close()

    def _unload_ollama(self) -> None:
        store = Store(self.settings.data_dir)
        try:
            if not unload_all(load_endpoint(self.config, "ollama").base_url):
                raise RuntimeError("로컬 Ollama 모델을 모두 내리지 못했다")
        finally:
            store.close()

    def configure(self, conn: sqlite3.Connection) -> None:
        with self._guard:
            configured = conn.execute("SELECT value FROM setting WHERE key='embedding.model'").fetchone()
            if configured and (name := json.loads(configured[0])) != self.embedding.model_name:
                self.embedding.configure(name)
            name = self.reranker_choice(conn)
            if name is not None and name != self.reranker.model_name:
                with self.lease.lock:
                    self.reranker.unload()
                    self.lease.forget_model("reranker")
                    self.reranker.model_name = name
            elif name is None and self.reranker.loaded:
                with self.lease.lock:
                    self.reranker.unload()
                    self.lease.forget_model("reranker")

    @staticmethod
    def reranker_choice(conn: sqlite3.Connection) -> str | None:
        row = conn.execute("SELECT value FROM setting WHERE key=?", (RERANKER_SETTING,)).fetchone()
        name = json.loads(row[0]) if row else None
        return name if isinstance(name, str) and name else None

    def rewrite(self, question: str, today: date) -> str:
        store = Store(self.settings.data_dir)
        try:
            llm = LlmGateway(WindowsCredentialStore(), self.settings.data_dir / "logs", config=self.config)
            stage = load_stage(self.config, QUERY_REWRITE_STAGE)

            def invoke() -> LlmResult:
                return llm.invoke(
                    store.writer,
                    QUERY_REWRITE_STAGE,
                    [HumanMessage(rewrite_context(today)), HumanMessage(question)],
                    DataClass.COMPANY_MAIL,
                )

            if stage.endpoint == "ollama":
                deadline = monotonic() + 5
                while True:
                    with self.lease.query_use(stage.model) as available:
                        if available:
                            result = invoke()
                            break
                    if monotonic() >= deadline or self._closing.is_set():
                        raise TimeoutError("검색 모델 준비 대기 시간 초과")
                    sleep(0.05)
            else:
                result = invoke()
            if result.status != "done":
                raise ValueError("질의 변환 실패")
            return result.text
        finally:
            store.close()

    def service(self, conn: sqlite3.Connection) -> SearchService:
        self.configure(conn)
        reranker = self.reranker if self.reranker_choice(conn) is not None else None
        return SearchService(self.embedding, rewrite_call=self.rewrite, reranker=reranker, lease=self.lease)

    def release_build(self) -> None:
        for user in ("embedding", "ollama"):
            self.lease.release_background(user)

    def close(self) -> None:
        self._closing.set()
        if self._warmup_thread is not None:
            self._warmup_thread.join(timeout=1)
        self.lease.release("reranker")
        self.lease.release("embedding")
        self.lease.release("ollama")

    def configuration(self, conn: sqlite3.Connection) -> dict[str, object]:
        stage = load_stage(self.config, QUERY_REWRITE_STAGE)
        # 지시문 원문 대신 요약값만 비교하고 평가 실행 기록에 남긴다.
        stage_digest = hashlib.sha256(json.dumps(asdict(stage), sort_keys=True).encode()).hexdigest()
        settings = {
            row[0]: json.loads(row[1])
            for row in conn.execute(
                "SELECT key,value FROM setting WHERE key LIKE 'search.%'"
                " OR key IN ('embedding.model','embedding.dim')"
            )
        }
        return {
            "stage_digest": stage_digest,
            "settings": settings,
            "tuning": tuning_summary(),
            "embedding": self.embedding.model_name,
            "reranker": self.reranker_choice(conn),
        }

    def evaluate_if_changed(self, store: Store) -> bool:
        conn = store.writer
        if conn.execute("SELECT 1 FROM search_eval_question WHERE enabled=1 LIMIT 1").fetchone() is None:
            return False
        self.configure(conn)
        configuration = self.configuration(conn)
        rerank = configuration["reranker"] is not None
        latest = conn.execute("SELECT settings FROM search_eval_run ORDER BY id DESC LIMIT 1").fetchone()
        if latest:
            previous = json.loads(latest[0])
            if (
                previous.get("configuration") == configuration
                and previous.get("rewrite")
                and previous.get("rerank") == rerank
                and previous.get("mode") == "hybrid"
            ):
                return False
        run_evaluation(
            conn, self.service(conn), rewrite=True, rerank=rerank, settings={"configuration": configuration}
        )
        return True
