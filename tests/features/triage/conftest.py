from __future__ import annotations

import shutil
from collections.abc import Iterator
from pathlib import Path

import pytest

from mailmgr.app.assembly import MIGRATIONS
from mailmgr.core.jobs import JobRunner, JobState
from mailmgr.core.store import Store
from mailmgr.features.ingestion.normalize import NORMALIZE, NormalizeJob
from mailmgr.features.ingestion.pst_job import PST_CAPTURE, PstCaptureJob, register_pst

from ..ingestion.conftest import SAMPLE_PST


@pytest.fixture(scope="session")
def normalized_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """샘플 PST 사본을 적재·정규화한 데이터 폴더(판정 전). 시험마다 이 폴더를 복사해 쓴다."""
    if not SAMPLE_PST.exists():
        pytest.skip(f"샘플 PST 없음: {SAMPLE_PST.name}")
    base = tmp_path_factory.mktemp("triage-base")
    pst = base / "copy.pst"
    shutil.copyfile(SAMPLE_PST, pst)
    store = Store(base / "data")
    store.migrate(MIGRATIONS)
    with store.batch() as conn:
        source_id = register_pst(conn, pst)
    cap = PstCaptureJob(store.blobs)
    runner = JobRunner(store, {PST_CAPTURE: cap, NORMALIZE: NormalizeJob(store.blobs)})
    assert runner.run(runner.submit(PST_CAPTURE, {"source_id": source_id})) == JobState.DONE
    cap.close()
    assert runner.run(runner.submit(NORMALIZE)) == JobState.DONE
    store.close()
    return base / "data"


@pytest.fixture
def sample_store(normalized_dir: Path, tmp_path: Path) -> Iterator[Store]:
    shutil.copytree(normalized_dir, tmp_path / "data")
    store = Store(tmp_path / "data")
    yield store
    store.close()
