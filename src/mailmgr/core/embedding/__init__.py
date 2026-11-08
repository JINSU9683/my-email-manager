"""로컬 임베딩 모델(초기 구축 때 고정, ADR-0008)."""

from mailmgr.core.embedding.model import (
    BATCH_SIZE,
    DEFAULT_MODEL,
    DIMENSION,
    MAX_TOKENS,
    Embedding,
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
    "LocalEmbedding",
    "ModelMismatch",
    "check_model",
]
