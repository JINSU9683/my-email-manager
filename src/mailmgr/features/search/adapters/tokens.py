"""미리보기에는 GPU 모델 대신 고정 모델의 로컬 토크나이저만 올린다."""

from functools import lru_cache

from mailmgr.features.search.domain.rules import TokenCounter


@lru_cache(maxsize=2)
def model_counter(model: str) -> TokenCounter:
    from transformers import AutoTokenizer

    tokenizer = AutoTokenizer.from_pretrained(model, local_files_only=True)

    def count(text: str) -> int:
        return len(tokenizer(text, add_special_tokens=False)["input_ids"])

    return count
