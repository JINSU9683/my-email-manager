"""질문 실행 한도. 설정 파일을 매 실행마다 읽는다."""

from dataclasses import asdict, dataclass
from typing import Any, Literal

from mailmgr.core.config import ConfigStore
from mailmgr.core.config.models import QaDocument

EvidenceMode = Literal["grader", "direct"]


@dataclass(frozen=True)
class Limits:
    max_calls: int = 8
    time_limit_s: int = 180
    evidence_mode: EvidenceMode = "grader"


def load_limits(config: ConfigStore) -> Limits:
    value = QaDocument.model_validate(config.get("qa", {}))
    return Limits(value.max_calls, value.time_limit_s, value.evidence_mode)


def save_limits(config: ConfigStore, limits: Limits, *, preserve_mode: bool = False) -> None:
    value = QaDocument.model_validate(asdict(limits))

    def update(doc: dict[str, Any]) -> None:
        data = value.model_dump()
        if preserve_mode:
            data["evidence_mode"] = QaDocument.model_validate(doc.get("qa", {})).evidence_mode
        doc["qa"] = data

    config.update_yaml("settings.yaml", update)
