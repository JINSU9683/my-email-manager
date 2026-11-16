"""질문 실행 한도. 설정 파일을 매 실행마다 읽는다."""

from dataclasses import asdict, dataclass

from mailmgr.core.config import ConfigStore
from mailmgr.core.config.models import QaDocument


@dataclass(frozen=True)
class Limits:
    max_calls: int = 8
    time_limit_s: int = 90


def load_limits(config: ConfigStore) -> Limits:
    value = QaDocument.model_validate(config.get("qa", {}))
    return Limits(value.max_calls, value.time_limit_s)


def save_limits(config: ConfigStore, limits: Limits) -> None:
    value = QaDocument.model_validate(asdict(limits))
    config.set("qa", value.model_dump())
