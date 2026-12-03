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


def test_tool_choice_round_trip(qa_store) -> None:
    from mailmgr.features.qa.settings import ToolChoice, load_tool_choice, save_agent_tools

    assert load_tool_choice(qa_store.config) == ToolChoice.empty()
    save_agent_tools(qa_store.config, "qa_main", ["list_unreplied", "plan", "plan"], ["period_digest"])
    save_agent_tools(qa_store.config, "qa_explore", ["sh"], [])
    choice = load_tool_choice(qa_store.config)
    assert choice.tools_off == {
        "qa_main": frozenset({"list_unreplied", "plan"}),
        "qa_explore": frozenset({"sh"}),
    }
    assert choice.skills_off == frozenset({"period_digest"})
    raw = qa_store.config.get("qa", {})["agents"]["qa_main"]
    assert raw == {"disabled_tools": ["list_unreplied", "plan"], "disabled_skills": ["period_digest"]}


def test_limits_save_keeps_agents(qa_store) -> None:
    from dataclasses import replace

    from mailmgr.features.qa.settings import load_limits, load_tool_choice, save_agent_tools, save_limits

    save_agent_tools(qa_store.config, "qa_main", ["plan"], [])
    save_limits(qa_store.config, replace(load_limits(qa_store.config), max_calls=8))
    assert load_tool_choice(qa_store.config).tools_off == {"qa_main": frozenset({"plan"})}
    assert load_limits(qa_store.config).max_calls == 8


def test_agent_save_keeps_limits(qa_store) -> None:
    from dataclasses import replace

    from mailmgr.features.qa.settings import load_limits, save_agent_tools, save_limits

    save_limits(qa_store.config, replace(load_limits(qa_store.config), max_calls=8))
    save_agent_tools(qa_store.config, "qa_main", ["plan"], [])
    assert load_limits(qa_store.config).max_calls == 8


def test_unknown_tool_name_kept(qa_store) -> None:
    """코드에서 잠시 뺀 도구의 설정은 남아야 되돌렸을 때 다시 꺼진 채로 쓰인다."""
    from mailmgr.features.qa.settings import load_tool_choice, save_agent_tools

    save_agent_tools(qa_store.config, "qa_main", ["gone_tool"], [])
    assert load_tool_choice(qa_store.config).tools_off["qa_main"] == frozenset({"gone_tool"})


def test_required_tool_rejected(qa_store) -> None:
    import pytest

    from mailmgr.features.qa.settings import save_agent_tools

    with pytest.raises(ValueError, match="submit_answer"):
        save_agent_tools(qa_store.config, "qa_main", ["submit_answer"], [])
    with pytest.raises(KeyError):
        save_agent_tools(qa_store.config, "qa_unknown", [], [])


def test_load_limits_ignores_agents(qa_store) -> None:
    from dataclasses import fields

    from mailmgr.features.qa.settings import Limits, load_limits, save_agent_tools

    save_agent_tools(qa_store.config, "qa_main", ["plan"], [])
    assert "agents" not in {f.name for f in fields(Limits)}
    load_limits(qa_store.config)
