"""자식 전용 백엔드. 기존 모델 구현의 수치·분석 규칙을 그대로 쓴다."""

from __future__ import annotations

import sys
from collections.abc import Callable
from typing import Any

from mailmgr.core.embedding import DEFAULT_MODEL, LocalEmbedding, ml_load_lock
from mailmgr.features.search.adapters.kiwi import KiwiTokenizer
from mailmgr.features.search.adapters.reranker import DEFAULT_RERANKER, LocalReranker


class LocalBackend:
    def __init__(self, options: dict[str, Any]) -> None:
        self.embedding = LocalEmbedding(options.get("embedding_name", DEFAULT_MODEL))
        self.reranker = LocalReranker(options.get("reranker_name", DEFAULT_RERANKER))
        self.tokenizer = KiwiTokenizer()
        self._warm_embedding = options.get("warm_embedding", False)
        self._kiwi_ready = False

    def warmup(self, event: Callable[[dict[str, Any]], None]) -> None:
        with ml_load_lock:
            self.tokenizer.preload()
        self._kiwi_ready = True
        event(self.status())
        if self._warm_embedding:
            self.embedding.preload()
            event(self.status())
            self.embedding.preload_query()
        event({"warmup": "ready", **self.status()})

    def status(self) -> dict[str, Any]:
        # 다른 차선이 torch를 불러오는 중이면 sys.modules의 torch에 cuda가 아직 없다. 그때는 0으로 본다.
        cuda = getattr(sys.modules.get("torch"), "cuda", None)
        reserved = float(cuda.memory_reserved()) / 1024**3 if cuda is not None else 0.0
        return {
            "kiwi_ready": self._kiwi_ready,
            "query_ready": self.embedding.query_ready,
            "tokenizer_ready": self.embedding._tokenizer is not None or self.embedding._model is not None,
            "embedding_loaded": self.embedding._model is not None,
            "reranker_loaded": self.reranker.loaded,
            "gpu_reserved_gb": reserved,
        }

    def execute(self, operation: str, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
        # 고정 허용 목록. 파이프로 임의 속성이나 코드를 실행하지 않는다.
        calls: dict[str, Callable[..., Any]] = {
            "embedding.configure": self._configure_embedding,
            "embedding.preload": self.embedding.preload,
            "embedding.preload_query": self.embedding.preload_query,
            "embedding.encode_documents": self.embedding.encode_documents,
            "embedding.encode_query": self.embedding.encode_query,
            "embedding.count_tokens": self.embedding.count_tokens,
            "embedding.count_tokens_batch": lambda texts: [self.embedding.count_tokens(t) for t in texts],
            "embedding.unload": self._unload_embedding,
            "reranker.score": self.reranker.score,
            "reranker.configure": self._configure_reranker,
            "reranker.unload": self._unload_reranker,
            "tokenizer.call": self.tokenizer,
            "tokenizer.analyze": self.tokenizer.analyze,
            "tokenizer.gram_phrases": self.tokenizer.gram_phrases,
            "tokenizer.preload": self.tokenizer.preload,
            "tokenizer.analyze_batch": lambda texts: [self.tokenizer.analyze(t) for t in texts],
        }
        return calls[operation](*args, **kwargs)

    def _configure_reranker(self, name: str) -> None:
        with ml_load_lock:
            if name != self.reranker.model_name:
                self.reranker.unload()
                self.reranker.model_name = name

    def _unload_reranker(self) -> None:
        with ml_load_lock:
            self.reranker.unload()

    def _unload_embedding(self) -> None:
        # 추론과 같은 순서(모델 잠금 → 적재 잠금)로 잡아 첫 import 도중 내리기도 안전하게 한다.
        with self.embedding._lock, ml_load_lock:
            self.embedding.unload()

    def _configure_embedding(self, name: str) -> None:
        with self.embedding._lock, self.embedding._query_lock, ml_load_lock:
            self.embedding.configure(name)
