"""서버 요청과 빌드 스레드가 공유하는 검색 모델 및 GPU 임대."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import date
from threading import RLock

from langchain_core.messages import HumanMessage, SystemMessage

from mailmgr.app.config import Settings
from mailmgr.core.embedding import LocalEmbedding
from mailmgr.core.jobs import GpuLease
from mailmgr.core.llm import DataClass, LlmGateway, WindowsCredentialStore, load_endpoint
from mailmgr.core.store import Store
from mailmgr.features.interpretation.adapters.ollama import unload_all
from mailmgr.features.search.adapters.reranker import LocalReranker
from mailmgr.features.search.domain.query import rewrite_prompt, tuning_summary
from mailmgr.features.search.evaluation import run_evaluation
from mailmgr.features.search.query import SearchService

QUERY_REWRITE_STAGE = "query_rewrite"


class SearchRuntime:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.embedding = LocalEmbedding()
        self.reranker = LocalReranker()
        self.lease = GpuLease(
            {
                "ollama": self._unload_ollama,
                "embedding": self.embedding.unload,
                "reranker": self.reranker.unload,
            }
        )
        self._guard = RLock()

    def _unload_ollama(self) -> None:
        store = Store(self.settings.data_dir)
        try:
            if not unload_all(load_endpoint(store.writer, "ollama").base_url):
                raise RuntimeError("로컬 Ollama 모델을 모두 내리지 못했다")
        finally:
            store.close()

    def configure(self, conn: sqlite3.Connection) -> None:
        with self._guard:
            configured = conn.execute("SELECT value FROM setting WHERE key='embedding.model'").fetchone()
            if configured and (name := json.loads(configured[0])) != self.embedding.model_name:
                self.embedding.configure(name)
            reranker = conn.execute("SELECT value FROM setting WHERE key='search.reranker_model'").fetchone()
            if reranker and (name := json.loads(reranker[0])) != self.reranker.model_name:
                with self.lease.lock:
                    self.reranker.unload()
                    self.reranker.model_name = name

    def rewrite(self, question: str, today: date) -> str:
        store = Store(self.settings.data_dir)
        try:
            llm = LlmGateway(WindowsCredentialStore(), self.settings.data_dir / "logs")
            result = llm.invoke(
                store.writer,
                QUERY_REWRITE_STAGE,
                [SystemMessage(rewrite_prompt(today)), HumanMessage(question)],
                DataClass.COMPANY_MAIL,
            )
            if result.status != "done":
                raise ValueError("질의 변환 실패")
            return result.text
        finally:
            store.close()

    def service(self, conn: sqlite3.Connection) -> SearchService:
        self.configure(conn)
        return SearchService(
            self.embedding, rewrite_call=self.rewrite, reranker=self.reranker, lease=self.lease
        )

    def release_build(self) -> None:
        for user in ("embedding", "ollama"):
            self.lease.release(user)

    def close(self) -> None:
        self.lease.release("reranker")
        self.release_build()

    def configuration(self, conn: sqlite3.Connection) -> dict[str, object]:
        stage = conn.execute("SELECT * FROM llm_stage WHERE stage=?", (QUERY_REWRITE_STAGE,)).fetchone()
        # 지시문 원문 대신 요약값만 비교하고 평가 실행 기록에 남긴다.
        stage_digest = hashlib.sha256(
            json.dumps(dict(stage) if stage else {}, sort_keys=True).encode()
        ).hexdigest()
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
            "reranker": self.reranker.model_name,
        }

    def evaluate_if_changed(self, store: Store) -> bool:
        conn = store.writer
        if conn.execute("SELECT 1 FROM search_eval_question WHERE enabled=1 LIMIT 1").fetchone() is None:
            return False
        self.configure(conn)
        configuration = self.configuration(conn)
        latest = conn.execute("SELECT settings FROM search_eval_run ORDER BY id DESC LIMIT 1").fetchone()
        if latest:
            previous = json.loads(latest[0])
            if (
                previous.get("configuration") == configuration
                and previous.get("rewrite")
                and previous.get("rerank")
                and previous.get("mode") == "hybrid"
            ):
                return False
        run_evaluation(
            conn, self.service(conn), rewrite=True, rerank=True, settings={"configuration": configuration}
        )
        return True
