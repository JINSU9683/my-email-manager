"""모든 자동 시험은 사용자 설정과 데이터로부터 격리한다."""

import os
import tempfile
from pathlib import Path

import pytest

# 수집 중 Settings를 만드는 모듈도 실제 사용자 폴더를 보지 않게 한다.
_collection_root = tempfile.TemporaryDirectory(prefix="mailmgr-tests-")
os.environ["MAILMGR_CONFIG_DIR"] = str(Path(_collection_root.name) / "config")
os.environ["MAILMGR_DATA_DIR"] = str(Path(_collection_root.name) / "data")


@pytest.fixture(autouse=True)
def isolated_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MAILMGR_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("MAILMGR_DATA_DIR", str(tmp_path / "data"))


@pytest.fixture(autouse=True)
def no_judge_retry_wait(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """채점 다시 시도의 실제 대기(10·30초)를 시험에서 건너뛴다. 기다린 초는 목록으로 볼 수 있다."""
    from mailmgr.features.qa import evaluation

    waits: list[float] = []
    monkeypatch.setattr(evaluation, "_retry_wait", lambda seconds, stopped: waits.append(seconds))
    return waits
