"""기존 포트의 원격 구현. 민감한 문자열의 최근 결과는 서버 메모리에만 둔다."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, Hashable, Sequence
from threading import Lock
from typing import Any, cast

from mailmgr.app.model_host.client import Lane, ModelHost, ModelOperationError, ModelProcessLost
from mailmgr.core.embedding import DEFAULT_MODEL, DIMENSION, EmbeddingNotReady
from mailmgr.core.embedding.readiness import query_readiness_active, query_readiness_remaining
from mailmgr.core.jobs.interrupt import JobInterrupted, is_job_call
from mailmgr.features.search.adapters.reranker import DEFAULT_RERANKER, RerankerUnavailable
from mailmgr.features.search.domain.grams import GRAM_COLUMNS, NOUN_POS
from mailmgr.features.search.domain.rules import (
    ATTACHMENT_KEYWORD_POS,
    MAIL_KEYWORD_POS,
    TokenCounter,
    attachment_keywords,
    attachment_prefix,
)


class _Recent:
    def __init__(self) -> None:
        self._guard = Lock()
        self._values: OrderedDict[Hashable, Any] = OrderedDict()

    def get(self, key: Hashable) -> Any:
        with self._guard:
            if key in self._values:
                self._values.move_to_end(key)
                return self._values[key]
            return None

    def put(self, key: Hashable, value: Any) -> None:
        with self._guard:
            self._values[key] = value
            self._values.move_to_end(key)
            if len(self._values) > 2048:
                self._values.popitem(last=False)

    def clear(self) -> None:
        with self._guard:
            self._values.clear()


def _call(host: ModelHost, lane: Lane, operation: str, *args: Any, **kwargs: Any) -> Any:
    for attempt in range(2):
        try:
            return host.call(operation, *args, lane=lane, **kwargs)
        except ModelProcessLost:
            if lane == "dialogue":
                raise
            if attempt:
                interrupted = JobInterrupted()
                interrupted.reason = "model_process_lost"
                raise interrupted from None
            # 다음 call은 사라진 자식을 한 번 새로 띄운다. failed 상태는 start가 거부한다.
    raise AssertionError("unreachable")


class RemoteEmbedding:
    dimension = DIMENSION

    def __init__(self, host: ModelHost, *, lane: Lane = "dialogue") -> None:
        self.host, self.lane = host, lane
        self._counts = _Recent()

    @property
    def model_name(self) -> str:
        return str(self.host.options.get("embedding_name", DEFAULT_MODEL))

    @model_name.setter
    def model_name(self, name: str) -> None:
        self.configure(name)

    def for_lane(self, lane: Lane) -> RemoteEmbedding:
        other = RemoteEmbedding(self.host, lane=lane)
        other._counts = self._counts
        return other

    def configure(self, model_name: str) -> None:
        if self.model_name != model_name:
            self._counts.clear()
            self.host.options["embedding_name"] = model_name
            self.host.options["warm_embedding"] = True
            if self.host.pid is not None:
                _call(self.host, "ingest", "embedding.configure", model_name)

    def preload(self, *, weights: bool = False) -> None:
        _call(self.host, "ingest", "embedding.preload", weights=weights)

    def preload_query(self) -> None:
        _call(self.host, "ingest", "embedding.preload_query")

    @property
    def query_ready(self) -> bool:
        return bool(self.host.status().get("query_ready")) and self.host.state == "ready"

    def encode_documents(self, texts: Sequence[str]) -> list[list[float]]:
        return cast(list[list[float]], _call(self.host, "ingest", "embedding.encode_documents", list(texts)))

    def encode_query(self, text: str, *, prefer_cpu: bool = False) -> list[float]:
        # 예열 완료를 기다리되 검색 요청이 가중치 읽기 뒤에 끝없이 서지 않는다.
        if self.host.pid is None:
            try:
                self.host.start()
            except ModelProcessLost as exc:
                raise EmbeddingNotReady("의미 검색 준비 중") from exc
        if not self.host.wait_query(query_readiness_remaining()):
            raise EmbeddingNotReady("의미 검색 준비 중")
        try:
            return cast(
                list[float],
                _call(self.host, "dialogue", "embedding.encode_query", text, prefer_cpu=prefer_cpu),
            )
        except (ModelProcessLost, ModelOperationError) as exc:
            raise EmbeddingNotReady("의미 검색 준비 중") from exc

    def count_tokens(self, text: str) -> int:
        return self.count_tokens_batch([text])[0]

    def count_tokens_batch(self, texts: Sequence[str]) -> list[int]:
        name = self.model_name
        known = {t: self._counts.get((name, t)) for t in texts}
        missing = [t for t, count in known.items() if count is None]
        if missing:
            if query_readiness_active() and not self.host.status().get("tokenizer_ready"):
                raise EmbeddingNotReady("검색 미리보기 토크나이저 준비 중")
            values = _call(self.host, self.lane, "embedding.count_tokens_batch", missing)
            for text, count in zip(missing, values, strict=True):
                known[text] = count
                if len(text) <= 20000:
                    self._counts.put((name, text), count)
        return [int(known[t]) for t in texts]

    def unload(self) -> None:
        if self.host.pid is not None:
            self.host.unload_gpu("embedding")


class RemoteReranker:
    def __init__(self, host: ModelHost) -> None:
        self.host = host

    @property
    def model_name(self) -> str:
        return str(self.host.options.get("reranker_name", DEFAULT_RERANKER))

    @model_name.setter
    def model_name(self, name: str) -> None:
        self.host.options["reranker_name"] = name
        if self.host.pid is not None:
            self.host.call("reranker.configure", name)

    @property
    def loaded(self) -> bool:
        return bool(self.host.status().get("reranker_loaded"))

    def score(self, query: str, documents: Sequence[str]) -> list[float]:
        try:
            return cast(list[float], self.host.call("reranker.score", query, list(documents)))
        except (ModelProcessLost, ModelOperationError) as exc:
            raise RerankerUnavailable("모델 프로세스 사용 불가") from exc

    def unload(self) -> None:
        if self.host.pid is not None:
            self.host.unload_gpu("reranker")


class RemoteTokenizer:
    def __init__(self, host: ModelHost, *, lane: Lane | None = None) -> None:
        self.host, self.lane = host, lane
        self._cache = _Recent()

    def _lane(self) -> Lane:
        return self.lane or ("ingest" if is_job_call() else "dialogue")

    def _cached(self, key: Hashable, compute: Callable[[], Any], text: str) -> Any:
        value = self._cache.get(key)
        if value is None:
            value = compute()
            if len(text) <= 20000:
                self._cache.put(key, value)
        # 사용자 코드가 리스트를 변경해 캐시를 오염시키지 않게 사본을 반환한다.
        return list(value) if isinstance(value, list) else value

    def preload(self) -> None:
        _call(self.host, "ingest", "tokenizer.preload")

    def __call__(self, text: str) -> str:
        return " ".join(form for form, tag in self.analyze(text) if tag.startswith(MAIL_KEYWORD_POS))

    def analyze(self, text: str, *, attachment: bool = False) -> list[tuple[str, str]]:
        return cast(
            list[tuple[str, str]],
            self._cached(
                ("analyze", text, attachment),
                lambda: _call(self.host, self._lane(), "tokenizer.analyze", text, attachment=attachment),
                text,
            ),
        )

    def analyze_batch(self, texts: Sequence[str]) -> list[list[tuple[str, str]]]:
        known = {t: self._cache.get(("analyze", t, False)) for t in texts}
        missing = [t for t, tokens in known.items() if tokens is None]
        if missing:
            values = _call(self.host, self._lane(), "tokenizer.analyze_batch", missing)
            for text, tokens in zip(missing, values, strict=True):
                known[text] = tokens
                if len(text) <= 20000:
                    self._cache.put(("analyze", text, False), tokens)
        return [list(known[t]) for t in texts]

    def gram_phrases(self, text: str, columns: Sequence[str] = GRAM_COLUMNS) -> list[str]:
        return cast(
            list[str],
            self._cached(
                ("grams", text, tuple(columns)),
                lambda: _call(self.host, self._lane(), "tokenizer.gram_phrases", text, tuple(columns)),
                text,
            ),
        )

    def file_keyword_tokens(self, text: str, description: str, count: TokenCounter) -> list[tuple[str, str]]:
        tokens = self.analyze(attachment_prefix(text, count), attachment=True)
        tags: dict[str, str] = {}
        for form, tag in tokens:
            if tag in ATTACHMENT_KEYWORD_POS and (form not in tags or tag in NOUN_POS):
                tags[form] = tag
        return [(form, tags[form]) for form in attachment_keywords(tokens)] + [
            (form, tag) for form, tag in self.analyze(description) if tag.startswith(MAIL_KEYWORD_POS)
        ]

    def file_keywords(self, text: str, description: str, count: TokenCounter) -> str:
        return " ".join(dict.fromkeys(form for form, _ in self.file_keyword_tokens(text, description, count)))
