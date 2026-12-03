"""메인 에이전트 스킬: 필요할 때 읽는 절차 문서(2026-11-29 사용자 결정).

패키지 `mailmgr/skills/<이름>/SKILL.md`를 쓰고, 설정 폴더 `skills/<이름>/SKILL.md`가 있으면 그것이 덮어쓴다.
머리글(`---`)에 `name`·`description`, 그 뒤가 본문이다. 틀린 파일은 그 스킬만 건너뛴다.
"""

import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from importlib.resources import files
from importlib.resources.abc import Traversable
from pathlib import Path
from typing import Literal

from langchain_core.messages import BaseMessage, HumanMessage

from mailmgr.core.config import ConfigStore
from mailmgr.core.llm.tools import ToolSpec

log = logging.getLogger(__name__)

NAME = re.compile(r"^[a-z][a-z0-9_]*$")
BUILTIN_COMMANDS = frozenset({"new", "clear", "compact", "context", "model", "rename", "help"})
DESCRIPTION_CHARS = 200
_HEAD = re.compile(r"\A---\r?\n(.*?)\r?\n---\r?\n?(.*)\Z", re.S)
SKILL_BANNER = "[스킬 지침: 따를 절차이며 근거가 아니다]"
CATALOG_HEAD = "스킬 목록: 질문이 설명에 맞으면 먼저 read_skill로 본문을 읽고 그 절차를 따른다."
TRUNCATED = "…(잘림)"
SKILL_MESSAGE_KEY = "qa_reinjected_skill"


@dataclass(frozen=True)
class Skill:
    name: str
    description: str
    body: str
    origin: Literal["package", "config"] = field(default="package", compare=False)
    """기본 스킬(패키지)인가 설정 폴더 스킬인가. 설정 화면에만 쓴다."""
    invocation: Literal["auto", "user"] = "auto"
    mode: Literal["interactive"] | None = None


def parse_skill(text: str, folder: str) -> Skill:
    """머리글의 name·description과 본문. 이름이 폴더와 다르거나 형식이 틀리면 ValueError."""
    match = _HEAD.match(text.lstrip("﻿"))
    if match is None:
        raise ValueError("머리글 없음")
    head: dict[str, str] = {}
    for line in match.group(1).splitlines():
        key, sep, value = line.partition(":")
        if sep:
            head[key.strip()] = value.strip()
    name, description = head.get("name", ""), head.get("description", "")
    if not NAME.fullmatch(name) or name != folder or name in BUILTIN_COMMANDS:
        raise ValueError(f"이름이 틀림: {name!r}")
    if not description or len(description) > DESCRIPTION_CHARS:
        raise ValueError("설명이 비었거나 200자를 넘음")
    invocation = head.get("invocation", "auto")
    mode = head.get("mode")
    if invocation not in ("auto", "user"):
        raise ValueError(f"invocation 값이 틀림: {invocation!r}")
    if mode is not None and (mode != "interactive" or invocation != "user"):
        raise ValueError(f"invocation {invocation!r}에 쓸 수 없는 mode: {mode!r}")
    return Skill(
        name,
        description,
        match.group(2).strip(),
        invocation="user" if invocation == "user" else "auto",
        mode="interactive" if mode is not None else None,
    )


def _read(folder: Traversable | Path, origin: Literal["package", "config"]) -> Skill | None:
    path = folder / "SKILL.md"
    if not path.is_file():
        return None
    try:
        return replace(parse_skill(path.read_text(encoding="utf-8"), folder.name), origin=origin)
    except (ValueError, OSError, UnicodeDecodeError) as exc:
        log.warning("스킬 파일을 건너뜀 %s: %s", path, exc)
        return None


def load_skills(config: ConfigStore | None = None) -> tuple[Skill, ...]:
    """패키지 스킬과 설정 폴더 스킬(같은 이름이면 설정 폴더)을 이름 순으로."""
    found: dict[str, Skill] = {}
    roots: list[Traversable | Path] = [files("mailmgr").joinpath("skills")]
    if config is not None:
        roots.append(config.path("skills"))
    for index, root in enumerate(roots):
        if not root.is_dir():
            continue
        for folder in root.iterdir():
            if folder.is_dir() and (skill := _read(folder, "config" if index else "package")) is not None:
                found[skill.name] = skill
    return tuple(found[name] for name in sorted(found))


def model_skills(skills: Sequence[Skill]) -> tuple[Skill, ...]:
    return tuple(skill for skill in skills if skill.invocation == "auto")


def skill_catalog(skills: Sequence[Skill]) -> str:
    """메인 시스템 프롬프트 끝에 붙이는 목록. 스킬이 없으면 빈 글."""
    if not skills:
        return ""
    return "\n".join([CATALOG_HEAD, *(f"- {s.name}: {s.description}" for s in skills)])


def read_skill_spec(skills: Sequence[Skill]) -> ToolSpec:
    return ToolSpec(
        "read_skill",
        "스킬 목록의 스킬 본문을 읽는다",
        dict(
            type="object",
            properties={"name": {"type": "string", "enum": [s.name for s in skills]}},
            required=["name"],
            additionalProperties=False,
        ),
    )


def skill_result(skill: Skill, limit: int) -> str:
    """표지와 본문. 한도를 넘으면 잘라 알린다."""
    text = f"{SKILL_BANNER}\n{skill.body}"
    return text if len(text) <= limit else text[: limit - len(TRUNCATED)] + TRUNCATED


def reinject(skills: Sequence[Skill], names: Sequence[str], *, ratio: float) -> list[BaseMessage]:
    by_name = {skill.name: skill for skill in skills}
    remaining = 25000
    messages: list[BaseMessage] = []
    for name in dict.fromkeys(reversed(names)):
        skill = by_name.get(name)
        if skill is None:
            continue  # 지금 없는(꺼진·지운) 스킬은 다시 읽을 수도 없다(2026-12-03)
        tokens = round(len(skill.body) * ratio)
        content = f"스킬 {name}: 본문이 필요하면 read_skill로 다시 읽으세요."
        if tokens <= min(5000, remaining):
            content = f"{SKILL_BANNER}\n스킬 {name}\n{skill.body}"
            remaining -= tokens
        messages.append(HumanMessage(content, response_metadata={SKILL_MESSAGE_KEY: name}))
    return messages
