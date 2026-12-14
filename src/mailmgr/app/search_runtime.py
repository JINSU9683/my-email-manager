"""서버 요청과 빌드 스레드가 공유하는 검색 모델 및 GPU 임대."""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
from collections.abc import Callable
from dataclasses import asdict, replace
from datetime import date
from functools import partial
from threading import Event, RLock, Thread
from time import monotonic, sleep

from langchain_core.messages import HumanMessage

from mailmgr.app.config import Settings
from mailmgr.app.gpu import GpuMonitor
from mailmgr.app.model_host import (
    ModelHost,
    ModelProcessLost,
    RemoteEmbedding,
    RemoteReranker,
    RemoteTokenizer,
)
from mailmgr.core.config import config_store
from mailmgr.core.config.start_date import load_cutoff
from mailmgr.core.file_skip import skip_rule
from mailmgr.core.jobs import GpuLease, JobInterrupted
from mailmgr.core.llm import (
    LlmGateway,
    LlmResult,
    WindowsCredentialStore,
    load_endpoint,
    load_stage,
)
from mailmgr.core.store import Store
from mailmgr.features.interpretation.adapters.ollama import unload_all, warm
from mailmgr.features.search.adapters.kiwi import Tokenizer, default_tokenizer, use_tokenizer
from mailmgr.features.search.adapters.tokens import CounterFactory, use_model_counter
from mailmgr.features.search.domain.query import TUNING, rewrite_context, tuning_summary
from mailmgr.features.search.evaluation import run_evaluation
from mailmgr.features.search.query import SearchService

QUERY_REWRITE_STAGE = "query_rewrite"
# 사내·외부 API 질의 변환의 최소 대기 시간(초).
EXTERNAL_REWRITE_TIMEOUT = 30.0
RERANKER_SETTING = "search.reranker_model"
# 기본은 끔: 샘플 평가에서 리랭커가 조정한 RRF보다 낫지 않았고 4B는 8GB GPU에서 너무 느렸다.
RERANKER_CHOICES = ("nlpai-lab/KURE-Reranker-nano", "Qwen/Qwen3-Reranker-4B")


class SearchRuntime:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.config = config_store(settings.config_dir)
        self.model_host = ModelHost(settings.data_dir)
        self.embedding = RemoteEmbedding(self.model_host)
        self.index_embedding = self.embedding.for_lane("ingest")
        self.reranker = RemoteReranker(self.model_host)
        self.tokenizer = RemoteTokenizer(self.model_host)
        self._previous_tokenizer: Tokenizer | None = None
        self._previous_counter: CounterFactory | None = None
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
            model_pid=lambda: self.model_host.pid,
            model_reserved=lambda: float(self.model_host.status().get("gpu_reserved_gb", 0)),
        )
        self.lease = GpuLease(
            {
                "ollama": self._unload_ollama,
                "embedding": self.embedding.unload,
                "reranker": self.reranker.unload,
            },
            checker=self._gpu_monitor.check,
            reclaim=self._gpu_monitor.reclaim,
        )
        self._guard = RLock()
        self._warmup_guard = RLock()
        self._warmup = {"embedding": "pending", "rewrite": "pending"}
        self._warmup_thread: Thread | None = None
        self._query_warmer: Thread | None = None
        self._rewrite_warmer: Thread | None = None
        self._closing = Event()

    def warmup_status(self) -> dict[str, object]:
        with self._warmup_guard:
            model = self.model_host.status()
            embedding = self._warmup["embedding"]
            if embedding not in {"unconfigured", "not_cached"}:
                embedding = "ready" if self.embedding.query_ready else model["state"]
            return {
                "ready": model["state"] == "ready"
                and embedding in {"ready", "unconfigured"}
                and self._warmup["rewrite"] in {"ready", "unconfigured", "external"},
                **self._warmup,
                "embedding": embedding,
                "model_process": model["state"],
            }

    def bind_tokenizer(self) -> None:
        if self._previous_tokenizer is None:
            self._previous_tokenizer = default_tokenizer()
            use_tokenizer(self.tokenizer)
            self._previous_counter = use_model_counter(lambda _model: self.embedding.count_tokens)

    def start_warmup(self) -> None:
        self.bind_tokenizer()
        self._warmup_thread = Thread(target=self._prepare_search, name="mailmgr-search-warmup", daemon=True)
        self._warmup_thread.start()

    def warm_query(self) -> None:
        """임베딩 모델을 고른 뒤 검색용 CPU 사본을 보조 스레드에서 미리 불러 둔다.

        서버 시작 때만 데우면 시작 뒤 고른 모델의 첫 대체 검색이 약 4초 걸린다.
        이미 불러 두었거나 데우는 중이면 아무것도 하지 않는다.
        """
        with self._warmup_guard:
            if self._closing.is_set() or (self._query_warmer is not None and self._query_warmer.is_alive()):
                return
            self._query_warmer = Thread(target=self._warm_query, name="mailmgr-query-warmup", daemon=True)
            self._query_warmer.start()

    def _warm_query(self) -> None:
        from mailmgr.app.build.models import cached_model

        if self._closing.is_set():
            return
        store = Store(self.settings.data_dir)
        try:
            self.configure(store.writer)
            if not self.embedding.query_ready and cached_model(self.embedding.model_name):
                self.model_host.options["warm_embedding"] = True
                self.embedding.preload_query()
                with self._warmup_guard:
                    self._warmup["embedding"] = "ready"
        except (JobInterrupted, ModelProcessLost, Exception):
            if not self._closing.is_set():
                logging.getLogger(__name__).exception("", extra={"safe_event": "search_warmup_exception"})
        finally:
            store.close()

    def _rewrite_state(self, tested: bool) -> str:
        stage = load_stage(self.config, QUERY_REWRITE_STAGE)
        if stage.endpoint != "ollama":
            return "external"
        if not tested:
            return "unconfigured"
        endpoint = load_endpoint(self.config, stage.endpoint)
        state = "pending"
        while not self._closing.is_set():
            with self.lease.query_use(stage.model) as available:
                if available:
                    return (
                        "ready" if warm(endpoint.base_url, stage.model, num_ctx=stage.num_ctx) else "failed"
                    )
            self._closing.wait(0.1)
        return state

    def warm_rewrite(self) -> None:
        """로컬 연결 시험에 성공한 뒤 질의 변환 모델을 다시 데운다.

        서버 시작 때 시험 전이라 "unconfigured"로 정한 상태가 그대로 남지 않게 한다(2026-11-26 파일럿 e2e).
        이미 준비됐거나 데우는 중이면 아무것도 하지 않는다.
        """
        with self._warmup_guard:
            if self._closing.is_set() or self._warmup["rewrite"] not in {"unconfigured", "failed"}:
                return
            if self._rewrite_warmer is not None and self._rewrite_warmer.is_alive():
                return
            self._warmup["rewrite"] = "pending"
            self._rewrite_warmer = Thread(
                target=self._warm_rewrite, name="mailmgr-rewrite-warmup", daemon=True
            )
            self._rewrite_warmer.start()

    def _warm_rewrite(self) -> None:
        store = Store(self.settings.data_dir)
        try:
            self.configure(store.writer)
            state = self._rewrite_state(True)
        except Exception:
            state = "failed"
            if not self._closing.is_set():
                logging.getLogger(__name__).exception("", extra={"safe_event": "search_warmup_exception"})
        finally:
            store.close()
        with self._warmup_guard:
            self._warmup["rewrite"] = state

    def _prepare_search(self) -> None:
        from mailmgr.app.build.models import cached_model

        if self._closing.is_set():
            return
        store = Store(self.settings.data_dir)
        try:
            conn = store.writer
            self.configure(conn)
            configured = conn.execute("SELECT value FROM setting WHERE key='embedding.model'").fetchone()
            tested = conn.execute("SELECT value FROM setting WHERE key='setup.ollama_tested'").fetchone()
            cached = bool(configured) and cached_model(self.embedding.model_name)
            self.model_host.options["warm_embedding"] = cached
            self.model_host.start()
            if cached and not self.embedding.query_ready:
                # 첫 검색이 준비 스레드보다 먼저 자식을 띄웠어도 CPU 예열 요청을 놓치지 않는다.
                self.model_host.submit("embedding.preload_query", lane="ingest")
            for component in ("embedding", "rewrite"):
                if self._closing.is_set():
                    return
                try:
                    if component == "embedding":
                        state = "unconfigured"
                        if configured:
                            state = "not_cached" if not cached else "starting"
                    else:
                        state = self._rewrite_state(bool(tested) and json.loads(tested[0]) is True)
                    with self._warmup_guard:
                        self._warmup[component] = state
                except Exception:
                    with self._warmup_guard:
                        self._warmup[component] = "failed"
                    logging.getLogger(__name__).exception("", extra={"safe_event": "search_warmup_exception"})
        except (JobInterrupted, ModelProcessLost):
            if not self._closing.is_set():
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

    def rewrite_limit(self) -> float:
        """질의 변환을 기다리는 시간. 로컬 Ollama는 8초 상한, 사내·외부 API는 단계 값과 30초 중 긴 값.

        외부 API 모델은 한 번에 10~15초가 걸려 8초 고정 상한에 매번 걸렸다(2026-11-26 e2e). 첫 결과는 변환을
        기다리지 않으므로 늘어난 시간은 보강 결과에만 걸린다(검색 설계 ① 질의 변환).
        """
        stage = load_stage(self.config, QUERY_REWRITE_STAGE)
        if stage.endpoint == "ollama":
            return min(stage.timeout, TUNING.rewrite_timeout)
        return max(stage.timeout, EXTERNAL_REWRITE_TIMEOUT)

    def rewrite(self, question: str, today: date) -> str:
        started = monotonic()
        store = Store(self.settings.data_dir)
        try:
            llm = LlmGateway(WindowsCredentialStore(), config=self.config)
            stage = load_stage(self.config, QUERY_REWRITE_STAGE)
            deadline = started + self.rewrite_limit()

            def invoke() -> LlmResult:
                return llm.invoke(
                    store.writer,
                    QUERY_REWRITE_STAGE,
                    [HumanMessage(rewrite_context(today, question)), HumanMessage(question)],
                    wait_limit=max(0.0, deadline - monotonic()),
                )

            if stage.endpoint == "ollama":
                gpu_deadline = min(deadline, monotonic() + 5)
                while True:
                    with self.lease.query_use(stage.model) as available:
                        if available:
                            result = invoke()
                            break
                    if monotonic() >= gpu_deadline or self._closing.is_set():
                        raise TimeoutError("검색 모델 준비 대기 시간 초과")
                    sleep(0.05)
            else:
                result = invoke()
            if result.status != "done":
                raise ValueError("질의 변환 실패")
            return result.text
        finally:
            store.close()

    def service(self, conn: sqlite3.Connection, *, today: Callable[[], date] = date.today) -> SearchService:
        self.configure(conn)
        reranker = self.reranker if self.reranker_choice(conn) is not None else None
        return SearchService(
            self.embedding,
            rewrite_call=self.rewrite,
            reranker=reranker,
            lease=self.lease,
            tuning=replace(TUNING, rewrite_timeout=self.rewrite_limit()),
            cutoff=partial(load_cutoff, self.config),
            skip=partial(skip_rule, self.config),
            today=today,
        )

    def release_build(self) -> None:
        for user in ("embedding", "ollama"):
            self.lease.release_background(user)

    def close(self) -> None:
        self._closing.set()
        self.model_host.close()
        for thread in (self._warmup_thread, self._query_warmer, self._rewrite_warmer):
            if thread is not None:
                thread.join(timeout=1)
        try:
            self.lease.release("ollama")
        except Exception:
            logging.getLogger(__name__).exception("", extra={"safe_event": "model_shutdown_unload_failed"})
        finally:
            if self._previous_tokenizer is not None and default_tokenizer() is self.tokenizer:
                use_tokenizer(self._previous_tokenizer)
                use_model_counter(self._previous_counter)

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

    def evaluate_if_changed(self, store: Store, evaluation: Store) -> bool:
        conn = store.writer
        if (
            evaluation.writer.execute("SELECT 1 FROM search_eval_question WHERE enabled=1 LIMIT 1").fetchone()
            is None
        ):
            return False
        self.configure(conn)
        configuration = self.configuration(conn)
        rerank = configuration["reranker"] is not None
        latest = evaluation.writer.execute(
            "SELECT settings FROM search_eval_run ORDER BY id DESC LIMIT 1"
        ).fetchone()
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
            conn,
            self.service(conn),
            eval_conn=evaluation.writer,
            rewrite=True,
            rerank=rerank,
            settings={"configuration": configuration},
        )
        return True
