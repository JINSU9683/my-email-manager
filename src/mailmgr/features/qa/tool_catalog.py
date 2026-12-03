"""설정 → 도구 화면의 목록: 에이전트별 도구 설명·인자·글자 수·켜짐과 스킬(2026-12-03).

목록과 순서는 agents.py, 정의는 각 모듈의 것을 그대로 쓴다. 글자 수는 모델에 보내는 JSON 기준이다.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

from mailmgr.features.qa.agents import AGENTS, AUTO_TOOLS, EXPLORE, MAIN
from mailmgr.features.qa.explore import EXPLORE_DEFINITIONS, explore_specs
from mailmgr.features.qa.settings import EvidenceMode, ToolChoice
from mailmgr.features.qa.skills import Skill, read_skill_spec
from mailmgr.features.qa.tools import MAIN_DEFINITIONS, main_specs


def catalog(
    skills: Sequence[Skill], choice: ToolChoice, evidence_mode: EvidenceMode = "grader"
) -> list[dict[str, Any]]:
    """skills는 꺼진 것까지 포함한 모든 스킬이다."""
    enabled_skills = [skill for skill in skills if skill.name not in choice.skills_off]
    agents: list[dict[str, Any]] = []
    for entry in AGENTS:
        off = choice.off(entry.stage)
        if entry is MAIN:
            available = {spec.name: spec for spec in main_specs(evidence_mode, enabled_skills)}
            active = {spec.name: spec for spec in main_specs(evidence_mode, enabled_skills, off)}
            fallback = {**MAIN_DEFINITIONS, "read_skill": read_skill_spec(())}
        elif entry is EXPLORE:
            available = fallback = EXPLORE_DEFINITIONS
            active = {spec.name: spec for spec in explore_specs(off)}
        else:
            available = active = fallback = {}
        tools = []
        for tool in entry.tools:
            name = tool.name
            spec = active.get(name) or available.get(name) or fallback[name]
            enabled = name in active
            auto = name in AUTO_TOOLS
            tools.append(
                {
                    "name": name,
                    "group": tool.group,
                    "description": spec.description,
                    "parameters": spec.parameters,
                    "chars": len(json.dumps(spec.native(), ensure_ascii=False)),
                    "enabled": enabled,
                    "configured_enabled": enabled if auto else tool.required or name not in off,
                    "available": name in available,
                    "required": tool.required,
                    "auto": auto,
                    "note": tool.note,
                }
            )
        agents.append(
            {
                "stage": entry.stage,
                "label": entry.label,
                "note": entry.note,
                "tools": tools,
                "skills": [
                    {
                        "name": skill.name,
                        "description": skill.description,
                        "body": skill.body,
                        "origin": skill.origin,
                        "invocation": skill.invocation,
                        "mode": skill.mode,
                        "enabled": skill.name not in choice.skills_off,
                    }
                    for skill in skills
                ]
                if entry.skills
                else None,
            }
        )
    return agents
