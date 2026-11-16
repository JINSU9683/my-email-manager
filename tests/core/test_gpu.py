from __future__ import annotations

import io
import json
from unittest.mock import patch

import pytest

from mailmgr.core.jobs import GpuLease
from mailmgr.features.interpretation.adapters.ollama import unload_all


def test_memory_shortage_waits_then_acquires_and_search_never_waits() -> None:
    from mailmgr.core.jobs.gpu import GpuMemory

    values = iter([GpuMemory(3, 2), GpuMemory(3, 4)])
    waited = []
    at = [0.0]

    def wait(seconds: float) -> None:
        waited.append(seconds)
        at[0] += seconds

    lease = GpuLease(
        {"embedding": lambda: None},
        checker=lambda *_: next(values),
        wait=wait,
        clock=lambda: at[0],
        poll_seconds=0.01,
    )
    lease.acquire("embedding", "model")
    assert waited and lease.owner == "embedding" and lease.waiting is None
    lease = GpuLease(
        {"reranker": lambda: None},
        checker=lambda *_: GpuMemory(3, 2),
        wait=lambda _: pytest.fail("검색이 기다림"),
    )
    with lease.search_use() as usable:
        assert not usable


@pytest.mark.parametrize("cancel", [False, True])
def test_memory_wait_timeout_and_cancel_interrupt_without_ownership(cancel: bool) -> None:
    from mailmgr.core.jobs.gpu import GpuInterrupted, GpuMemory

    at = [0.0]
    lease = GpuLease(
        {"embedding": lambda: None},
        checker=lambda *_: GpuMemory(3, 2),
        clock=lambda: at[0],
        wait=lambda seconds: at.__setitem__(0, at[0] + seconds),
        poll_seconds=0.1,
    )
    lease.configure_wait(timeout=0.3, stop_requested=lambda: cancel and at[0] > 0)
    with pytest.raises(GpuInterrupted) as caught:
        lease.acquire("embedding")
    assert caught.value.reason == (None if cancel else "gpu_busy")
    assert lease.owner is None and lease.waiting is None


def test_handoff_unloads_previous_before_next_load() -> None:
    events: list[str] = []
    lease = GpuLease(
        {"ollama": lambda: events.append("ollama 내림"), "embedding": lambda: events.append("embedding 내림")}
    )
    lease.acquire("ollama")
    events.append("ollama 올림")
    lease.acquire("ollama")
    lease.acquire("embedding")
    events.append("embedding 올림")
    lease.acquire("ollama")
    events.append("ollama 올림")
    lease.release("embedding")
    assert events == ["ollama 올림", "ollama 내림", "embedding 올림", "embedding 내림", "ollama 올림"]
    assert lease.owner == "ollama"


def test_query_lease_waits_for_build_release_and_survives_build_cleanup() -> None:
    events = []
    lease = GpuLease(
        {
            "embedding": lambda: events.append("embedding"),
            "ollama": lambda: events.append("ollama"),
            "reranker": lambda: None,
        }
    )
    lease.acquire("embedding")
    with lease.query_use("rewrite") as available:
        assert not available
    lease.release_background("embedding")
    with lease.query_use("rewrite") as available:
        assert available and lease.owner == "ollama"
    lease.release_background("ollama")
    assert lease.owner == "ollama" and events == ["embedding"]
    with lease.search_use() as available:
        assert available
    lease.release("reranker")


def test_ollama_warm_uses_local_prompt_free_keep_alive() -> None:
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from mailmgr.features.interpretation.adapters.ollama import warm

    response = MagicMock()
    response.__enter__.return_value = SimpleNamespace(status=200)
    with patch("urllib.request.urlopen", return_value=response) as request:
        assert warm("http://localhost:11434/v1", "local-model")
        sent = request.call_args.args[0]
        assert sent.full_url == "http://localhost:11434/api/generate"
        assert json.loads(sent.data) == {"model": "local-model", "stream": False, "keep_alive": -1}
        assert not warm("https://outside.test", "model")
        assert request.call_count == 1
        # 실제 호출과 같은 문맥 길이로 올려야 첫 호출에서 다시 올리지 않는다.
        assert warm("http://localhost:11434/v1", "local-model", num_ctx=32768)
        assert json.loads(request.call_args.args[0].data)["options"] == {"num_ctx": 32768}


def test_failed_unload_does_not_transfer_lease() -> None:
    def fail() -> None:
        raise RuntimeError("내리기 실패")

    lease = GpuLease({"ollama": fail, "embedding": lambda: None})
    lease.acquire("ollama")
    with pytest.raises(RuntimeError):
        lease.acquire("embedding")
    assert lease.owner == "ollama"


def test_all_ollama_models_are_unloaded_and_remote_is_rejected() -> None:
    body = io.BytesIO(json.dumps({"models": [{"name": "vision"}, {"name": "summary"}]}).encode())
    with (
        patch("urllib.request.urlopen", return_value=body) as request,
        patch("mailmgr.features.interpretation.adapters.ollama.unload", return_value=True) as unload,
    ):
        assert unload_all("http://127.0.0.1:11434/v1")
        assert request.call_args.args[0] == "http://127.0.0.1:11434/api/ps"
        assert [c.args[1] for c in unload.call_args_list] == ["vision", "summary"]
        assert not unload_all("https://outside.test")
        assert request.call_count == 1
