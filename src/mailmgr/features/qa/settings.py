"""질문 실행 한도. 설정 파일을 매 실행마다 읽는다."""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from typing import Any, Literal

from mailmgr.core.config import ConfigStore
from mailmgr.core.config.models import AgentToolsDocument, QaDocument
from mailmgr.core.llm.config import Endpoint, StageConfig, is_qa_gpu_endpoint, load_endpoint, load_stage
from mailmgr.features.qa.agents import AGENTS, AUTO_TOOLS, MAIN, agent
from mailmgr.features.qa.skills import Skill, load_skills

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


@contextmanager
def use_remote_routes(routes: QaRoutes | None) -> Iterator[None]:
    token = _remote_routes.set(routes)
    try:
        yield
    finally:
        _remote_routes.reset(token)


def load_limits(config: ConfigStore) -> Limits:
    value = QaDocument.model_validate(config.get("qa", {}))
    return Limits(**value.model_dump(exclude={"agents", "trace"}))


def load_trace_enabled(config: ConfigStore) -> bool:
    return QaDocument.model_validate(config.get("qa", {})).trace.enabled


def save_trace_enabled(config: ConfigStore, enabled: bool) -> None:
    def update(doc: dict[str, Any]) -> None:
        qa = dict(doc.get("qa", {}))
        qa["trace"] = {"enabled": enabled}
        QaDocument.model_validate(qa)
        doc["qa"] = qa

    config.update_yaml("settings.yaml", update)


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
        data = value.model_dump(exclude={"agents", "trace"})
        # 도구·스킬 설정과 상세 기록 설정은 실행 한도와 따로 저장한다(save_agent_tools·save_trace_enabled).
        for key in ("agents", "trace"):
            if key in doc.get("qa", {}):
                data[key] = doc["qa"][key]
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


@dataclass(frozen=True)
class ToolChoice:
    """에이전트별로 끌 수 있는 도구와 현재 스킬에 적용하는 꺼짐 설정."""

    tools_off: Mapping[str, frozenset[str]] = field(default_factory=dict)
    skills_off: frozenset[str] = frozenset()

    def off(self, stage: str) -> frozenset[str]:
        return self.tools_off.get(stage, frozenset())


def load_tool_choice(config: ConfigStore, skills: Sequence[Skill] | None = None) -> ToolChoice:
    agents = QaDocument.model_validate(config.get("qa", {})).agents
    tools = {}
    for entry in AGENTS:
        if (doc := agents.get(entry.stage)) is not None:
            off = frozenset(doc.disabled_tools).intersection(entry.names) - entry.required - AUTO_TOOLS
            if off:
                tools[entry.stage] = off
    main = agents.get(MAIN.stage)
    skill_names = (skill.name for skill in (load_skills(config) if skills is None else skills))
    return ToolChoice(
        tools, frozenset(main.disabled_skills).intersection(skill_names) if main else frozenset()
    )


def save_agent_tools(
    config: ConfigStore,
    stage: str,
    tools: Mapping[str, bool],
    skills: Mapping[str, bool],
) -> None:
    """파일 잠금 안에서 요청에 든 이름의 켜짐 여부만 반영한다."""
    entry = agent(stage)
    if tools and not entry.tools:
        raise ValueError("이 에이전트에는 바꿀 도구가 없습니다")
    if unknown := sorted(name for name, enabled in tools.items() if not enabled and name not in entry.names):
        raise ValueError(f"알 수 없는 도구입니다: {', '.join(unknown)}")
    if blocked := sorted(name for name in entry.required if tools.get(name) is False):
        raise ValueError(f"필수 도구는 끌 수 없습니다: {', '.join(blocked)}")
    if skills and not entry.skills:
        raise ValueError("이 에이전트는 스킬 설정을 지원하지 않습니다")

    def update(doc: dict[str, Any]) -> None:
        qa = doc.setdefault("qa", {})
        previous = QaDocument.model_validate(qa).agents.get(stage, AgentToolsDocument())
        value = AgentToolsDocument(
            disabled_tools=_merge_disabled(previous.disabled_tools, tools),
            disabled_skills=_merge_disabled(previous.disabled_skills, skills),
        )
        qa.setdefault("agents", {})[stage] = value.model_dump()
        QaDocument.model_validate(qa)

    config.update_yaml("settings.yaml", update)


def _merge_disabled(previous: Sequence[str], changes: Mapping[str, bool]) -> list[str]:
    disabled = dict.fromkeys(previous)
    for name, enabled in changes.items():
        if enabled:
            disabled.pop(name, None)
        else:
            disabled[name] = None
    return list(disabled)
