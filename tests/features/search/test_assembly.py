from __future__ import annotations

import sys
from types import SimpleNamespace

import pytest

from mailmgr.app.assembly import handlers, pin_embedding
from mailmgr.app.config import Settings
from mailmgr.app.model_host import RemoteEmbedding
from mailmgr.core.embedding import LocalEmbedding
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


def test_unload_clears_cache_after_partial_model_load(monkeypatch: pytest.MonkeyPatch) -> None:
    cleared: list[bool] = []
    torch = SimpleNamespace(cuda=SimpleNamespace(empty_cache=lambda: cleared.append(True)))
    monkeypatch.setitem(sys.modules, "torch", torch)
    model = LocalEmbedding()
    assert model._model is None
    model.unload()
    assert cleared == [True]
