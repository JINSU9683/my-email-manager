"""설정 → 도구 화면의 목록: 에이전트별 도구 설명·인자·글자 수·켜짐과 스킬(2026-12-03).

목록과 순서는 agents.py, 정의는 각 모듈의 것을 그대로 쓴다. 글자 수는 모델에 보내는 JSON 기준이다.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

from mailmgr.core.llm.tools import ToolSpec
from mailmgr.features.qa.agents import AGENTS, AUTO_TOOLS, MAIN, AgentEntry
from mailmgr.features.qa.explore import EXPLORE_DEFINITIONS
from mailmgr.features.qa.settings import ToolChoice
from mailmgr.features.qa.skills import Skill, read_skill_spec
from mailmgr.features.qa.tools import MAIN_DEFINITIONS


def _definitions(entry: AgentEntry, skills: Sequence[Skill]) -> dict[str, ToolSpec]:
    if entry is MAIN:
        return {**MAIN_DEFINITIONS, "read_skill": read_skill_spec(skills)}
    return dict(EXPLORE_DEFINITIONS)


def catalog(skills: Sequence[Skill], choice: ToolChoice) -> list[dict[str, Any]]:
    """skills는 꺼진 것까지 포함한 모든 스킬이다."""
    enabled_skills = [skill for skill in skills if skill.name not in choice.skills_off]
    agents: list[dict[str, Any]] = []
    for entry in AGENTS:
        specs = _definitions(entry, skills) if entry.tools else {}
        off = choice.off(entry.stage)
        tools = []
        for tool in entry.tools:
            spec = specs[tool.name]
            if tool.required:
                enabled = True
            elif tool.name in AUTO_TOOLS:
                enabled = bool(enabled_skills)
            else:
                enabled = tool.name not in off
            tools.append(
                {
                    "name": tool.name,
                    "group": tool.group,
                    "description": spec.description,
                    "parameters": spec.parameters,
                    "chars": len(json.dumps(spec.native(), ensure_ascii=False)),
                    "enabled": enabled,
                    "required": tool.required,
                    "auto": tool.name in AUTO_TOOLS,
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
                        "enabled": skill.name not in choice.skills_off,
                    }
                    for skill in skills
                ]
                if entry.skills
                else None,
            }
        )
    return agents
