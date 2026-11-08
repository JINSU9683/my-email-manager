from __future__ import annotations

import shutil
from collections.abc import Iterator
from pathlib import Path

import pytest

from mailmgr.core.jobs import JobRunner, JobState
from mailmgr.core.store import Store
from mailmgr.features.attachments.service import EXTRACT, ExtractJob
from mailmgr.features.triage.service import TRIAGE, TriageJob, current_state

from ..triage.test_triage import NEWSLETTER, FakeLlm


@pytest.fixture(scope="session")
def extracted_dir(normalized_dir: Path, tmp_path_factory: pytest.TempPathFactory) -> Path:
    """샘플을 모두 등재로 판정하고 첨부 추출까지 마친 데이터 폴더. 시험마다 복사해 쓴다."""
    base = tmp_path_factory.mktemp("attachments-base") / "data"
    shutil.copytree(normalized_dir, base)
    store = Store(base)
    runner = JobRunner(
        store,
        {
            TRIAGE: TriageJob(FakeLlm({NEWSLETTER: ("indexed", 0.9)})),
            EXTRACT: ExtractJob(store.blobs, current_state),
        },
    )
    assert runner.run(runner.submit(TRIAGE)) == JobState.DONE
    assert runner.run(runner.submit(EXTRACT)) == JobState.DONE
    store.close()
    return base


@pytest.fixture
def extracted_store(extracted_dir: Path, tmp_path: Path) -> Iterator[Store]:
    shutil.copytree(extracted_dir, tmp_path / "data")
    store = Store(tmp_path / "data")
    yield store
    store.close()
