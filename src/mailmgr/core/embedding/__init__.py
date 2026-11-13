"""로컬 임베딩 모델(초기 구축 때 고정, ADR-0008)."""

from mailmgr.core.embedding.load_lock import ml_load_lock
from mailmgr.core.embedding.model import (
    BATCH_SIZE,
    DEFAULT_MODEL,
    DIMENSION,
    MAX_TOKENS,
    Embedding,
    EmbeddingNotReady,
    LocalEmbedding,
    ModelMismatch,
    check_model,
)

__all__ = [
    "BATCH_SIZE",
    "DEFAULT_MODEL",
    "DIMENSION",
    "MAX_TOKENS",
    "Embedding",
    "EmbeddingNotReady",
    "LocalEmbedding",
    "ModelMismatch",
    "check_model",
    "ml_load_lock",
]
