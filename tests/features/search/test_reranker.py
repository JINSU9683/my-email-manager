from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from mailmgr.features.search.adapters.reranker import LocalReranker, RerankerUnavailable


@pytest.mark.slow
def test_qwen_yes_no_scoring_uses_chat_suffix_and_last_token(monkeypatch: pytest.MonkeyPatch) -> None:
    import torch

    tensor = torch.tensor
    prompts: list[str] = []
    calls: list[dict[str, Any]] = []

    class Tokenizer:
        def encode(self, text: str, **kwargs: object) -> list[int]:
            prompts.append(text)
            return [1, 2]

        def convert_tokens_to_ids(self, token: str) -> int:
            return {"no": 1, "yes": 2}[token]

    def model(**kwargs: Any) -> Any:
        calls.append(kwargs)
        return SimpleNamespace(logits=tensor([[[0.0, -1.0, 2.0, 0.0]]]))

    monkeypatch.setattr(torch, "tensor", lambda data, device: tensor(data, device="cpu"))
    reranker = LocalReranker()
    reranker._model, reranker._tokenizer = model, Tokenizer()
    scores = reranker.score("예산", ["검토 본문"])
    assert scores == pytest.approx([0.952574], abs=1e-6)
    assert calls[0]["logits_to_keep"] == 1
    assert "<Query>: 예산" in prompts[0] and "<Document>: 검토 본문" in prompts[0]
    assert "<think>\n\n</think>" in prompts[-1]


@pytest.mark.slow
def test_uncached_reranker_does_not_download(monkeypatch: pytest.MonkeyPatch) -> None:
    import huggingface_hub

    calls: list[bool] = []

    def missing(name: str, *, local_files_only: bool) -> str:
        calls.append(local_files_only)
        raise OSError("not cached")

    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    monkeypatch.setattr(huggingface_hub, "snapshot_download", missing)
    with pytest.raises(RerankerUnavailable, match="모델 없음"):
        LocalReranker().score("질문", ["본문"])
    assert calls == [True]
