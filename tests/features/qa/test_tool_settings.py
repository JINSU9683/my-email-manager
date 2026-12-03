"""에이전트 도구·스킬 설정(2026-12-03, 설계 agent-tools-settings-design.md)."""

from __future__ import annotations

from mailmgr.features.qa.skills import Skill

MAIN_ORDER = [
    "semantic_search",
    "explore",
    "list_mails",
    "find_people",
    "thread_status",
    "sh",
    "plan",
    "calculate",
    "find_attachment",
    "ask_image",
    "list_unreplied",
    "submit_answer",
]
SKILL = Skill("period_digest", "기간 정리", "절차")


def test_tool_lists_match_before_change() -> None:
    """모두 켠 설정에서 모델에 보내는 도구 목록·순서가 목록을 옮기기 전과 같다."""
    from mailmgr.features.qa.explore import EXPLORE_TOOLS, explore_specs
    from mailmgr.features.qa.tools import DIRECT_TOOLS, MAIN_TOOLS, main_specs

    assert [s.name for s in MAIN_TOOLS] == MAIN_ORDER
    assert [s.name for s in DIRECT_TOOLS] == [*MAIN_ORDER[:-1], "recall", "submit_answer"]
    assert DIRECT_TOOLS[0].description != MAIN_TOOLS[0].description  # 원문 반환판
    assert [s.name for s in EXPLORE_TOOLS] == ["sh", "ask_image", "find_attachment", "report"]
    assert main_specs("grader", ()) == MAIN_TOOLS
    assert main_specs("direct", ()) == DIRECT_TOOLS
    assert explore_specs() == EXPLORE_TOOLS
    with_skill = [s.name for s in main_specs("direct", (SKILL,))]
    assert with_skill[-3:] == ["recall", "read_skill", "submit_answer"]


def test_agent_entries() -> None:
    from mailmgr.features.qa.agents import AGENTS, EXPLORE, MAIN, SEMANTIC_SEARCH, agent

    assert [a.stage for a in AGENTS] == ["qa_main", "qa_explore", "qa_semantic_search"]
    assert MAIN.names == (*MAIN_ORDER[:-1], "recall", "read_skill", "submit_answer")
    assert MAIN.required == frozenset({"submit_answer"})
    assert MAIN.skills and not EXPLORE.skills
    assert EXPLORE.required == frozenset({"report"})
    assert SEMANTIC_SEARCH.tools == ()
    assert agent("qa_explore") is EXPLORE
    assert {t.group for t in MAIN.tools} == {"builtin"}
