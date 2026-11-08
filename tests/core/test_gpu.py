from __future__ import annotations

import io
import json
from unittest.mock import patch

import pytest

from mailmgr.core.jobs import GpuLease
from mailmgr.features.interpretation.adapters.ollama import unload_all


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
