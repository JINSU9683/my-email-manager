from __future__ import annotations

import sys
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from mailmgr.app.assembly import handlers, pin_embedding, release_ollama
from mailmgr.app.config import Settings
from mailmgr.app.model_host import RemoteEmbedding
from mailmgr.core.config import default_config_store
from mailmgr.core.embedding import LocalEmbedding
from mailmgr.core.llm import load_endpoint, save_endpoint
from mailmgr.core.store import Store
from mailmgr.features.interpretation.service import FILES, MAILS, FilesJob, MailsJob
from mailmgr.features.search.service import INDEX, IndexJob


def test_saved_local_model_path_and_shared_gpu_lease(store: Store) -> None:
    path = r"C:\models\KURE-v3"
    with store.batch() as conn:
        pin_embedding(conn, path, 1024)
    jobs = handlers(store, Settings(data_dir=store.data_dir), None)
    index, files, mails = jobs[INDEX], jobs[FILES], jobs[MAILS]
    assert isinstance(index, IndexJob)
    assert isinstance(files, FilesJob) and files.acquire is not None
    assert isinstance(mails, MailsJob) and mails.acquire is not None
    assert isinstance(index.embedding, RemoteEmbedding)
    assert index.embedding.model_name == path and index.embedding.host.pid is None
    assert index.embedding.lane == "ingest"
    files.acquire()
    assert index.lease.owner == "ollama"
    mails.acquire()
    assert index.lease.owner == "ollama"


def test_gpu_unload_uses_saved_ollama_address(store: Store) -> None:
    with store.batch():
        pass  # Defaults no longer need database registration.
        save_endpoint(
            default_config_store(),
            replace(load_endpoint(default_config_store(), "ollama"), base_url="http://localhost:11435"),
        )
    with patch("mailmgr.app.assembly.unload_all", return_value=True) as unload:
        release_ollama(store.writer)
        unload.assert_called_once_with("http://localhost:11435")


def test_unload_clears_cache_after_partial_model_load(monkeypatch: pytest.MonkeyPatch) -> None:
    cleared: list[bool] = []
    torch = SimpleNamespace(cuda=SimpleNamespace(empty_cache=lambda: cleared.append(True)))
    monkeypatch.setitem(sys.modules, "torch", torch)
    model = LocalEmbedding()
    assert model._model is None
    model.unload()
    assert cleared == [True]
