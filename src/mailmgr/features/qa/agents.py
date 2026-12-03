"""에이전트별 도구 목록: 어떤 에이전트가 어떤 도구를 어떤 순서로 쓰는가의 유일한 출처.

실행(`tools.main_specs`, `explore.explore_specs`)과 설정 화면(`tool_catalog`)이 모두 이 목록을 읽는다.
도구 정의와 실행 분기는 각 모듈에 있고, 여기에는 이름·묶음·필수·안내만 둔다
(에이전트 도구·스킬 설정 설계, 2026-12-03).

커스텀 도구를 넣을 때: 정의·실행을 해당 모듈에 만들고, 여기 그 에이전트 목록에 `ToolEntry(이름, "custom")`을
넣는다. 목록 순서가 모델에 보내는 순서다.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

Group = Literal["builtin", "custom"]

# 켜진 스킬이 있으면 저절로 들어가는 도구. 화면에서 켜고 끄지 않는다.
AUTO_TOOLS = frozenset({"read_skill"})
# 근거 방식이 "메인이 직접"(direct)일 때만 쓰는 도구.
DIRECT_ONLY = frozenset({"recall"})


@dataclass(frozen=True)
class ToolEntry:
    name: str
    group: Group = "builtin"
    required: bool = False
    note: str | None = None


@dataclass(frozen=True)
class AgentEntry:
    stage: str
    label: str
    tools: tuple[ToolEntry, ...]
    skills: bool = False
    note: str | None = None

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(tool.name for tool in self.tools)

    @property
    def required(self) -> frozenset[str]:
        return frozenset(tool.name for tool in self.tools if tool.required)


MAIN = AgentEntry(
    "qa_main",
    "메인 에이전트",
    (
        ToolEntry("semantic_search"),
        ToolEntry("explore"),
        ToolEntry("list_mails"),
        ToolEntry("find_people"),
        ToolEntry("thread_status"),
        ToolEntry("sh"),
        ToolEntry("plan"),
        ToolEntry("calculate"),
        ToolEntry("find_attachment"),
        ToolEntry("ask_image"),
        ToolEntry("list_unreplied"),
        ToolEntry("recall", note='근거 방식이 "메인이 직접"일 때만 쓰입니다'),
        ToolEntry("read_skill", note="켜진 스킬이 있으면 자동으로 들어갑니다"),
        ToolEntry("submit_answer", required=True),
    ),
    skills=True,
)
EXPLORE = AgentEntry(
    "qa_explore",
    "읽기·탐색",
    (
        ToolEntry("sh", note="끄면 읽기·탐색이 메일 본문을 읽지 못합니다"),
        ToolEntry("ask_image"),
        ToolEntry("find_attachment"),
        ToolEntry("report", required=True),
    ),
)
SEMANTIC_SEARCH = AgentEntry("qa_semantic_search", "근거 찾기", (), note="도구 없이 정해진 순서로 동작합니다")
AGENTS = (MAIN, EXPLORE, SEMANTIC_SEARCH)


def agent(stage: str) -> AgentEntry:
    for entry in AGENTS:
        if entry.stage == stage:
            return entry
    raise KeyError(stage)
