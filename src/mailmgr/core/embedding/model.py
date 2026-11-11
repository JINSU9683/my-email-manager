"""고정 로컬 임베딩. 무거운 라이브러리와 모델은 처음 필요할 때만 올린다."""

from __future__ import annotations

import math
import sys
from collections import OrderedDict
from collections.abc import Sequence
from threading import RLock
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from sentence_transformers import SentenceTransformer

DEFAULT_MODEL = "nlpai-lab/KURE-v3"
DIMENSION = 1024
MAX_TOKENS = 1024
BATCH_SIZE = 16


class Embedding(Protocol):
    model_name: str
    dimension: int

    def encode_documents(self, texts: Sequence[str]) -> list[list[float]]: ...
    def encode_query(self, text: str) -> list[float]: ...
    def count_tokens(self, text: str) -> int: ...
    def unload(self) -> None: ...


class ModelMismatch(ValueError):
    """색인에 고정된 모델·차원과 실행 설정이 다르다."""


def _normalize(vector: list[float]) -> list[float]:
    # bfloat16에서 normalize_embeddings가 계산한 길이는 반올림 오차가 있다.
    # 축소된 벡터를 Python float로 다시 정규화한 뒤 float32로 저장한다(PoC-4).
    norm = math.sqrt(math.fsum(x * x for x in vector))
    if len(vector) != DIMENSION or not math.isfinite(norm) or norm == 0:
        raise ValueError("모델이 올바른 1024차원 벡터를 반환하지 않았다")
    return [x / norm for x in vector]


def check_model(model: str, dimension: int, saved_model: object, saved_dimension: object) -> None:
    if dimension != DIMENSION:
        raise ModelMismatch(f"검색 벡터는 {DIMENSION}차원이어야 한다")
    if (saved_model is not None and saved_model != model) or (
        saved_dimension is not None and saved_dimension != dimension
    ):
        raise ModelMismatch("임베딩 모델·차원이 고정 설정과 다르다. 색인을 처음부터 다시 만들어야 한다")


class LocalEmbedding:
    dimension = DIMENSION

    def __init__(self, name_or_path: str = DEFAULT_MODEL) -> None:
        self.model_name = name_or_path
        self._model: SentenceTransformer | None = None
        self._cpu_model: SentenceTransformer | None = None
        self._lock = RLock()
        self._query_lock = RLock()
        self._tokenizer: Any = None
        self._token_counts: OrderedDict[str, int] = OrderedDict()

    def configure(self, model_name: str) -> None:
        with self._lock, self._query_lock:
            if model_name != self.model_name:
                self._unload()
                self.model_name = model_name
                self._cpu_model = None
                self._tokenizer = None
                self._token_counts.clear()

    def _load(self) -> SentenceTransformer:
        if self._model is None:
            import torch
            from sentence_transformers import SentenceTransformer

            model = SentenceTransformer(
                self.model_name,
                truncate_dim=DIMENSION,
                device="cuda" if torch.cuda.is_available() else "cpu",
                model_kwargs={"attn_implementation": "sdpa", "torch_dtype": torch.bfloat16},
            )
            model.max_seq_length = MAX_TOKENS
            self._model = model
        return self._model

    def count_tokens(self, text: str) -> int:
        with self._lock:
            if text in self._token_counts:
                self._token_counts.move_to_end(text)
                return self._token_counts[text]
            count = self._count_tokens(text)
            # 사내 본문은 메모리에만 보관하고 모델 변경 시 폐기한다.
            if len(text) <= 20000:
                self._token_counts[text] = count
                if len(self._token_counts) > 2048:
                    self._token_counts.popitem(last=False)
            return count

    def _count_tokens(self, text: str) -> int:
        # 토큰 수만 셀 때는 GPU 모델을 올리지 않고 같은 모델의 토크나이저만 쓴다.
        if self._model is not None:
            tokenizer = self._model.tokenizer
        else:
            if self._tokenizer is None:
                from transformers import AutoTokenizer

                self._tokenizer = AutoTokenizer.from_pretrained(self.model_name)
            tokenizer = self._tokenizer
        return len(tokenizer(text, add_special_tokens=False)["input_ids"])

    def encode_documents(self, texts: Sequence[str]) -> list[list[float]]:
        with self._lock:
            return self._encode_documents(texts)

    def _encode_documents(self, texts: Sequence[str]) -> list[list[float]]:
        if not texts:
            return []
        result: list[list[float]] = (
            self._load()
            .encode_document(
                list(texts), batch_size=BATCH_SIZE, normalize_embeddings=True, show_progress_bar=False
            )
            .tolist()
        )
        return [_normalize(vector) for vector in result]

    def encode_query(self, text: str, *, prefer_cpu: bool = False) -> list[float]:
        # 적재 추론이 잠금을 가진 동안은 예열한 CPU 사본으로 검색한다.
        if not prefer_cpu and self._lock.acquire(blocking=False):
            try:
                if self._model is not None:
                    values: list[float] = self._model.encode_query(text, normalize_embeddings=True).tolist()
                    return _normalize(values)
            finally:
                self._lock.release()
        with self._query_lock:
            if self._cpu_model is None:
                from sentence_transformers import SentenceTransformer

                self._cpu_model = SentenceTransformer(
                    self.model_name,
                    truncate_dim=DIMENSION,
                    device="cpu",
                    model_kwargs={"attn_implementation": "sdpa"},
                )
                self._cpu_model.max_seq_length = MAX_TOKENS
            model = self._cpu_model
            result: list[float] = model.encode_query(text, normalize_embeddings=True).tolist()
            return _normalize(result)

    def unload(self) -> None:
        with self._lock:
            self._unload()

    def _unload(self) -> None:
        self._model = None
        # 생성자가 중간에 실패한 경우에도 이미 할당한 CUDA 캐시는 비운다.
        if "torch" in sys.modules:
            import torch

            torch.cuda.empty_cache()
