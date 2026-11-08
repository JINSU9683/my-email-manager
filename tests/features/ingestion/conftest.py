from __future__ import annotations

import shutil
from collections.abc import Iterator
from pathlib import Path

import pytest

from mailmgr.core.store import CORE_MIGRATIONS, Store
from mailmgr.features.ingestion.schema import INGESTION_MIGRATIONS

# 샘플 배포본(Git 추적 제외). 판이 바뀌면 새 날짜·버전 폴더가 생기므로 여기서 판을 고른다.
SAMPLE_DIR = Path(__file__).resolve().parents[3] / "pst_sample" / "2026-11-08_v1.0.0"
SAMPLE_PST = SAMPLE_DIR / "dummy_emails_for_rag_2026-11-08_v1.0.0.pst"
GROUND_TRUTH = SAMPLE_DIR / "ground_truth_2026-11-08_v1.0.0.json"


@pytest.fixture(scope="session")
def sample_pst(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """샘플 PST의 사본. 원본은 건드리지 않는다. 샘플이 없는 PC(저장소에 넣지 않는다)에서는 건너뛴다."""
    if not SAMPLE_PST.exists():
        pytest.skip(f"샘플 PST 없음: {SAMPLE_PST.name}")
    dst = tmp_path_factory.mktemp("pst") / "copy.pst"
    shutil.copyfile(SAMPLE_PST, dst)
    return dst


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    s = Store(tmp_path / "data")
    s.migrate([*CORE_MIGRATIONS, *INGESTION_MIGRATIONS])
    yield s
    s.close()
