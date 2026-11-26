"""모델 상태 조회는 torch를 불러오는 도중에도 실패하지 않는다(2026-11-26 e2e: 모델 프로세스 반복 종료)."""

from __future__ import annotations

import sys
import types

import pytest

from mailmgr.app.model_host.local import LocalBackend


def test_status_tolerates_torch_still_importing(monkeypatch: pytest.MonkeyPatch) -> None:
    # 다른 차선이 import torch 중이면 sys.modules에는 cuda가 아직 없는 모듈이 있다.
    monkeypatch.setitem(sys.modules, "torch", types.ModuleType("torch"))
    status = LocalBackend({}).status()
    assert status["gpu_reserved_gb"] == 0.0
