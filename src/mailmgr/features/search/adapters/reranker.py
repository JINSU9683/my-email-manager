"""Qwen3 yes/no logit 재채점. 캐시가 없으면 다운로드하지 않고 생략한다."""

from __future__ import annotations

import gc
import json
import math
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Protocol

from mailmgr.core.embedding import ml_load_lock

DEFAULT_RERANKER = "Qwen/Qwen3-Reranker-4B"


class Reranker(Protocol):
    model_name: str

    def score(self, query: str, documents: Sequence[str]) -> list[float]: ...
    def unload(self) -> None: ...


class RerankerUnavailable(RuntimeError):
    pass


class LocalReranker:
    def __init__(self, name_or_path: str = DEFAULT_RERANKER) -> None:
        self.model_name = name_or_path
        self._model: Any = None
        self._tokenizer: Any = None
        self._classifier = False
        self._device = "cuda"

    def _load(self) -> None:
        if self._model is not None:
            return
        # 임베딩·토크나이저 적재와 같은 잠금으로 첫 import 경합(ImportError)을 막는다.
        with ml_load_lock:
            if self._model is None:
                self._load_unlocked()

    def _load_unlocked(self) -> None:
        import torch
        from transformers import AutoModelForCausalLM, AutoModelForSequenceClassification, AutoTokenizer

        # 온라인 PC에서도 검색 요청이 수 GB 다운로드를 유발하지 않는다.
        path = self.model_name
        if not Path(path).is_dir():
            from huggingface_hub import snapshot_download

            try:
                path = snapshot_download(path, local_files_only=True)
            except OSError as exc:
                raise RerankerUnavailable("모델 없음") from exc
        try:
            config = json.loads((Path(path) / "config.json").read_text(encoding="utf-8"))
            self._classifier = any(
                "ForSequenceClassification" in name for name in config.get("architectures", [])
            )
            self._device = "cuda" if torch.cuda.is_available() else "cpu"
            if not self._classifier and self._device == "cpu":
                raise RerankerUnavailable("GPU 없음")
            if self._device == "cuda" and not torch.cuda.is_available():
                raise RerankerUnavailable("GPU 없음")
            self._tokenizer = AutoTokenizer.from_pretrained(path, padding_side="left", local_files_only=True)
            loader: Any = (
                AutoModelForSequenceClassification.from_pretrained
                if self._classifier
                else AutoModelForCausalLM.from_pretrained
            )
            self._model = (
                loader(
                    path,
                    dtype=(
                        torch.float32
                        if self._device == "cpu"
                        else torch.bfloat16
                        if torch.cuda.is_bf16_supported()
                        else torch.float16
                    ),
                    attn_implementation="sdpa",
                    local_files_only=True,
                )
                .to(self._device)
                .eval()
            )
        except (OSError, RuntimeError, ValueError) as exc:
            self.unload()
            raise RerankerUnavailable("모델 로드 실패") from exc

    def score(self, query: str, documents: Sequence[str]) -> list[float]:
        if not documents:
            return []
        self._load()
        import torch

        if self._classifier:
            with torch.inference_mode():
                values: list[float] = []
                for at in range(0, len(documents), 8):
                    batch = list(documents[at : at + 8])
                    encoded = self._tokenizer(
                        [query] * len(batch),
                        batch,
                        padding=True,
                        truncation=True,
                        max_length=2048,
                        return_tensors="pt",
                    ).to(self._device)
                    values.extend(self._model(**encoded).logits.reshape(-1).float().tolist())
            return values

        prefix = (
            "<|im_start|>system\nJudge whether the Document meets the requirements based on the Query "
            'and the Instruct provided. Note that the answer can only be "yes" or "no".'
            "<|im_end|>\n<|im_start|>user\n"
        )
        suffix = "<|im_end|>\n<|im_start|>assistant\n<think>\n\n</think>\n\n"
        result: list[float] = []
        yes = self._tokenizer.convert_tokens_to_ids("yes")
        no = self._tokenizer.convert_tokens_to_ids("no")
        # 한 문서씩 실행해 16GB에서 입력 묶음 때문에 메모리가 넘치지 않게 한다.
        for document in documents:
            prompt = (
                "<Instruct>: Given a web search query, retrieve relevant passages that answer the query\n"
                f"<Query>: {query}\n<Document>: {document}"
            )
            body = self._tokenizer.encode(prompt, add_special_tokens=False, truncation=True, max_length=1800)
            ids = (
                self._tokenizer.encode(prefix, add_special_tokens=False)
                + body
                + self._tokenizer.encode(suffix, add_special_tokens=False)
            )
            tokens = torch.tensor([ids], device=self._device)
            with torch.inference_mode():
                logits = (
                    self._model(input_ids=tokens, attention_mask=torch.ones_like(tokens), logits_to_keep=1)
                    .logits[0, -1, [no, yes]]
                    .float()
                )
                value = float(torch.softmax(logits, dim=-1)[1].item())
            if not math.isfinite(value):
                raise RerankerUnavailable("점수 오류")
            result.append(value)
        return result

    @property
    def loaded(self) -> bool:
        return self._model is not None

    def unload(self) -> None:
        self._model = None
        self._tokenizer = None
        gc.collect()
        import torch

        torch.cuda.empty_cache()
