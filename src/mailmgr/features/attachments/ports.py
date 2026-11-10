"""Office 개체 모델 읽기의 경계. 작업은 COM을 직접 참조하지 않는다."""

from __future__ import annotations

from pathlib import Path
from typing import Protocol

from mailmgr.features.attachments.domain.result import Extracted


class OfficeReader(Protocol):
    def available(self) -> dict[str, bool]: ...

    def read(self, path: Path, app: str, timeout: float) -> Extracted: ...
