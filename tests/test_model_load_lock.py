"""무거운 ML import·모델 적재 직렬화 시험. 단위 시험은 가짜 모듈만 쓰고, 실제 경합은 옵트인이다."""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
import threading
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from mailmgr.core.embedding import LocalEmbedding, ml_load_lock
from mailmgr.features.search.adapters.reranker import LocalReranker
from mailmgr.features.search.adapters.tokens import model_counter


class Recorder:
    """가짜 SentenceTransformer 생성이 열릴 때까지 멈춰 있는 동안 다른 적재가 끼어드는지 기록한다."""

    def __init__(self) -> None:
        self.events: list[str] = []
        self.entered = threading.Event()
        self.gate = threading.Event()
        self._first = True

    def sentence_transformer(self, name: str, **kwargs: object) -> SimpleNamespace:
        self.events.append("model:start")
        if self._first:
            self._first = False
            self.entered.set()
            assert self.gate.wait(5)
        self.events.append("model:end")
        return SimpleNamespace(max_seq_length=0)

    def tokenizer(self, *args: object, **kwargs: object) -> Callable[..., dict[str, list[int]]]:
        self.events.append("tokenizer")
        return lambda text, **kw: {"input_ids": [1, 2, 3]}


@pytest.fixture
def recorder(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Recorder:
    rec = Recorder()
    cuda = SimpleNamespace(
        is_available=lambda: False, empty_cache=lambda: None, is_bf16_supported=lambda: False
    )
    monkeypatch.setitem(
        sys.modules,
        "torch",
        SimpleNamespace(cuda=cuda, bfloat16="bf16", float16="f16", float32="f32"),
    )
    monkeypatch.setitem(
        sys.modules, "sentence_transformers", SimpleNamespace(SentenceTransformer=rec.sentence_transformer)
    )
    loader = SimpleNamespace(
        from_pretrained=lambda *a, **k: SimpleNamespace(
            to=lambda device: SimpleNamespace(eval=lambda: "model")
        )
    )
    monkeypatch.setitem(
        sys.modules,
        "transformers",
        SimpleNamespace(
            AutoTokenizer=SimpleNamespace(from_pretrained=rec.tokenizer),
            AutoModelForCausalLM=loader,
            AutoModelForSequenceClassification=loader,
        ),
    )
    (tmp_path / "config.json").write_text(
        '{"architectures": ["XForSequenceClassification"]}', encoding="utf-8"
    )
    model_counter.cache_clear()
    return rec


def _second_loads(tmp_path: Path) -> dict[str, Callable[[], object]]:
    return {
        "embedding_tokenizer": lambda: LocalEmbedding("other").count_tokens("본문"),
        "search_preview_counter": lambda: model_counter("other"),
        "reranker": lambda: LocalReranker(str(tmp_path))._load(),
    }


@pytest.mark.timing
@pytest.mark.parametrize("second", ["embedding_tokenizer", "search_preview_counter", "reranker"])
def test_tokenizer_load_waits_while_another_thread_builds_the_model(
    recorder: Recorder, tmp_path: Path, second: str
) -> None:
    errors: list[BaseException] = []

    def run(fn: Callable[[], object]) -> None:
        try:
            fn()
        except BaseException as exc:
            errors.append(exc)

    first = threading.Thread(target=run, args=(LocalEmbedding("first")._load,))
    first.start()
    assert recorder.entered.wait(5)
    other = threading.Thread(target=run, args=(_second_loads(tmp_path)[second],))
    other.start()
    other.join(0.4)
    # 모델을 만드는 동안에는 다른 스레드의 토크나이저·리랭커 적재가 시작되지 않는다.
    assert other.is_alive()
    assert recorder.events == ["model:start"]
    recorder.gate.set()
    first.join(5)
    other.join(5)
    assert not first.is_alive() and not other.is_alive() and errors == []
    assert recorder.events == ["model:start", "model:end", "tokenizer"]


def test_load_lock_is_reentrant_for_same_thread(recorder: Recorder) -> None:
    recorder.gate.set()
    model = LocalEmbedding()
    with ml_load_lock:  # 같은 스레드 안에서 중첩해도 막히지 않는다.
        model._load()
    assert recorder.events == ["model:start", "model:end"]


def test_preloaded_weights_survive_unload_and_are_used_without_rebuilding(recorder: Recorder) -> None:
    """멈춘 뒤 보조 스레드가 다 읽은 가중치는 GPU 임대 반환(unload)으로 버리지 않고 재개 때 쓴다."""
    recorder.gate.set()
    model = LocalEmbedding()
    model.preload(weights=False)
    assert recorder.events == ["tokenizer"]  # 실행 목록용 토크나이저만, 가중치는 아직 읽지 않는다.
    model.preload(weights=True)
    assert recorder.events == ["tokenizer", "model:start", "model:end"]
    model.unload()  # 일시정지 때 임대 반환
    model.preload(weights=True)  # 재개
    loaded = model._load()
    assert loaded is model._load() and model._staged is None
    assert recorder.events == ["tokenizer", "model:start", "model:end"]
    # 모델 설정이 바뀌면 읽어 둔 가중치를 쓰지 않는다.
    model.unload()
    model.preload(weights=True)
    model.configure("other")
    assert model._staged is None


REAL_RACE = textwrap.dedent(
    """
    import sys, threading, time
    from mailmgr.core.embedding import LocalEmbedding

    delay = float(sys.argv[1])
    errors = []

    def load():
        try:
            LocalEmbedding()._load()
        except Exception as exc:
            errors.append("A " + repr(exc)[:300])

    def count():
        time.sleep(delay)
        try:
            LocalEmbedding().count_tokens("경합 시험")
        except Exception as exc:
            errors.append("B " + repr(exc)[:300])

    threads = [threading.Thread(target=load), threading.Thread(target=count)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    print("ERRORS", errors)
    sys.exit(1 if errors else 0)
    """
)


@pytest.mark.skipif(os.environ.get("MAILMGR_TEST_EMBED") != "1", reason="실제 KURE-v3 선택 시험")
@pytest.mark.parametrize("delay", ["1.5", "2.0", "2.5"])
def test_real_model_load_and_tokenizer_import_do_not_race(delay: str) -> None:
    """새 프로세스에서 모델 적재 중간에 다른 스레드가 첫 토크나이저 import를 해도 ImportError가 없다."""
    env: dict[str, Any] = {**os.environ, "HF_HUB_OFFLINE": "1", "HF_HUB_DISABLE_TELEMETRY": "1"}
    for attempt in range(3):
        done = subprocess.run(
            [sys.executable, "-I", "-c", REAL_RACE, delay],
            capture_output=True,
            text=True,
            env=env,
            timeout=300,
            check=False,
        )
        assert done.returncode == 0, f"{attempt}: {done.stdout[-500:]} {done.stderr[-500:]}"
