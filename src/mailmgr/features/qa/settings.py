"""질문 실행 한도. 설정 파일을 매 실행마다 읽는다."""

from dataclasses import asdict, dataclass
from typing import Any, Literal

from mailmgr.core.config import ConfigStore
from mailmgr.core.config.models import QaDocument

EvidenceMode = Literal["grader", "direct"]
ParallelMode = Literal["auto", "off"]


@dataclass(frozen=True)
class Limits:
    max_calls: int = 20
    time_limit_s: int = 300
    evidence_mode: EvidenceMode = "grader"
    parallel_subagents: ParallelMode = "off"
    auto_compact: bool = True
    auto_compact_pct: int = 100


def load_limits(config: ConfigStore) -> Limits:
    value = QaDocument.model_validate(config.get("qa", {}))
    return Limits(**value.model_dump())


def save_limits(
    config: ConfigStore,
    limits: Limits,
    *,
    preserve_mode: bool = False,
    preserve_parallel: bool = False,
    preserve_auto_compact: bool = False,
    preserve_auto_compact_pct: bool = False,
) -> None:
    value = QaDocument.model_validate(asdict(limits))

    def update(doc: dict[str, Any]) -> None:
        data = value.model_dump()
        if preserve_mode or preserve_parallel or preserve_auto_compact or preserve_auto_compact_pct:
            previous = QaDocument.model_validate(doc.get("qa", {}))
            if preserve_mode:
                data["evidence_mode"] = previous.evidence_mode
            if preserve_parallel:
                data["parallel_subagents"] = previous.parallel_subagents
            if preserve_auto_compact:
                data["auto_compact"] = previous.auto_compact
            if preserve_auto_compact_pct:
                data["auto_compact_pct"] = previous.auto_compact_pct
        doc["qa"] = data

    config.update_yaml("settings.yaml", update)
