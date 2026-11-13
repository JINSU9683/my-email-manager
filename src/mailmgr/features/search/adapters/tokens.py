"""미리보기의 토큰 수 포트. 서버는 모델 프로세스의 콜백을 연결한다."""

from collections.abc import Callable
from functools import lru_cache

from mailmgr.core.embedding import ml_load_lock
from mailmgr.features.search.domain.rules import TokenCounter

CounterFactory = Callable[[str], TokenCounter]
_factory: CounterFactory | None = None


def use_model_counter(factory: CounterFactory | None) -> CounterFactory | None:
    """모델별 카운터를 연결하고 이전 연결을 돌려준다. None이면 로컬 도구의 기본 경로다."""
    global _factory
    previous, _factory = _factory, factory
    model_counter.cache_clear()
    return previous


@lru_cache(maxsize=2)
def model_counter(model: str) -> TokenCounter:
    if _factory is not None:
        return _factory(model)
    with ml_load_lock:
        from transformers import AutoTokenizer

        tokenizer = AutoTokenizer.from_pretrained(model, local_files_only=True)

    def count(text: str) -> int:
        return len(tokenizer(text, add_special_tokens=False)["input_ids"])

    return count
