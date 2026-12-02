"""질문 실행 한도. 설정 파일을 매 실행마다 읽는다."""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from typing import Any, Literal

from mailmgr.core.config import ConfigStore
from mailmgr.core.config.models import QaDocument
from mailmgr.core.llm.config import Endpoint, StageConfig, is_qa_gpu_endpoint, load_endpoint, load_stage

EvidenceMode = Literal["grader", "direct"]
ParallelMode = Literal["auto", "off"]
AGENT_STAGES = (
    "qa_main",
    "qa_semantic_search",
    "qa_explore",
    "qa_verify",
    "qa_inquiry",
    "qa_compact",
    "qa_coverage",
    "qa_route",
)
type QaRoutes = dict[str, tuple[StageConfig, Endpoint]]
_remote_routes: ContextVar[QaRoutes | None] = ContextVar("qa_remote_routes", default=None)


@dataclass(frozen=True)
class Limits:
    max_calls: int = 20
    time_limit_s: int = 300
    evidence_mode: EvidenceMode = "grader"
    parallel_subagents: ParallelMode = "off"
    auto_compact: bool = True
    auto_compact_pct: int = 100
    max_concurrent: int = 3


def _configured_route(config: ConfigStore, stage: str) -> tuple[StageConfig, Endpoint]:
    value = load_stage(config, stage)
    return value, load_endpoint(config, value.endpoint)


def qa_route(config: ConfigStore, stage: str) -> tuple[StageConfig, Endpoint]:
    routes = _remote_routes.get()
    original = routes.get(stage) if routes is not None else None
    if original is None:
        return _configured_route(config, stage)
    try:
        current = _configured_route(config, stage)
    except KeyError:
        return original
    # 이미 원격 자리를 쓴 실행은 새 로컬 설정을 다음 실행부터 쓴다.
    return original if is_qa_gpu_endpoint(current[1]) else current


def remote_routes(config: ConfigStore) -> QaRoutes | None:
    try:
        with config.locked():
            routes: QaRoutes = {}
            for stage in AGENT_STAGES:
                value, endpoint = _configured_route(config, stage)
                if is_qa_gpu_endpoint(endpoint):
                    return None
                routes[stage] = value, endpoint
            return (
                None
                if any(error.file == str(config.path("settings.yaml")) for error in config.errors())
                else routes
            )
    except (KeyError, OSError, TypeError, ValueError):
        return None


def is_remote_only(config: ConfigStore) -> bool:
    return remote_routes(config) is not None


@contextmanager
def use_remote_routes(routes: QaRoutes | None) -> Iterator[None]:
    token = _remote_routes.set(routes)
    try:
        yield
    finally:
        _remote_routes.reset(token)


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
    preserve_max_concurrent: bool = False,
) -> None:
    value = QaDocument.model_validate(asdict(limits))

    def update(doc: dict[str, Any]) -> None:
        data = value.model_dump()
        if any(
            (
                preserve_mode,
                preserve_parallel,
                preserve_auto_compact,
                preserve_auto_compact_pct,
                preserve_max_concurrent,
            )
        ):
            previous = QaDocument.model_validate(doc.get("qa", {}))
            if preserve_mode:
                data["evidence_mode"] = previous.evidence_mode
            if preserve_parallel:
                data["parallel_subagents"] = previous.parallel_subagents
            if preserve_auto_compact:
                data["auto_compact"] = previous.auto_compact
            if preserve_auto_compact_pct:
                data["auto_compact_pct"] = previous.auto_compact_pct
            if preserve_max_concurrent:
                data["max_concurrent"] = previous.max_concurrent
        doc["qa"] = data

    config.update_yaml("settings.yaml", update)
