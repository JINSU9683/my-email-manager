"""에이전트 도구·스킬 설정(2026-12-03, 설계 agent-tools-settings-design.md)."""

from __future__ import annotations

import json

import pytest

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


def test_registered_tools_have_definitions_and_main_execution_branches() -> None:
    import ast
    from inspect import getsource
    from textwrap import dedent

    from mailmgr.features.qa.agents import AGENTS, EXPLORE, MAIN, SEMANTIC_SEARCH
    from mailmgr.features.qa.explore import EXPLORE_DEFINITIONS
    from mailmgr.features.qa.skills import read_skill_spec
    from mailmgr.features.qa.tools import MAIN_DEFINITIONS, MAIN_SH, SUBAGENT_TOOLS, Executor

    definitions = {
        MAIN.stage: {*MAIN_DEFINITIONS, read_skill_spec(()).name},
        EXPLORE.stage: set(EXPLORE_DEFINITIONS),
        SEMANTIC_SEARCH.stage: set(),
    }
    for entry in AGENTS:
        assert not (set(entry.names) - definitions[entry.stage]), entry.stage

    tree = ast.parse(dedent(getsource(Executor._execute_main)))
    comparisons = (
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Compare) and ast.unparse(node.left) == "call.name"
    )
    handled = {
        node.comparators[0].value for node in comparisons if isinstance(node.comparators[0], ast.Constant)
    }
    # 이 이름들은 상수 또는 별도 실행 경로로 처리한다.
    handled.update((*SUBAGENT_TOOLS, MAIN_SH.name, "read_skill", "submit_answer"))
    assert not (set(MAIN.names) - handled)


def test_tool_choice_round_trip(qa_store) -> None:
    from mailmgr.features.qa.settings import ToolChoice, load_tool_choice, save_agent_tools

    assert load_tool_choice(qa_store.config) == ToolChoice.empty()
    qa_store.config.set("qa.agents.qa_main.disabled_tools", ["list_unreplied", "plan", "plan"])
    save_agent_tools(qa_store.config, "qa_main", {"plan": False}, {"period_digest": False})
    save_agent_tools(qa_store.config, "qa_explore", {"sh": False}, {})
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

    save_agent_tools(qa_store.config, "qa_main", {"plan": False}, {})
    save_limits(qa_store.config, replace(load_limits(qa_store.config), max_calls=8))
    assert load_tool_choice(qa_store.config).tools_off == {"qa_main": frozenset({"plan"})}
    assert load_limits(qa_store.config).max_calls == 8


def test_agent_save_keeps_limits(qa_store) -> None:
    from dataclasses import replace

    from mailmgr.features.qa.settings import load_limits, save_agent_tools, save_limits

    save_limits(qa_store.config, replace(load_limits(qa_store.config), max_calls=8))
    save_agent_tools(qa_store.config, "qa_main", {"plan": False}, {})
    assert load_limits(qa_store.config).max_calls == 8


def test_unknown_tool_name_kept(qa_store) -> None:
    """코드에서 잠시 뺀 도구의 설정은 남아야 되돌렸을 때 다시 꺼진 채로 쓰인다."""
    from mailmgr.features.qa.settings import load_tool_choice, save_agent_tools

    config = qa_store.config
    config.set(
        "qa.agents",
        {
            "qa_main": {
                "disabled_tools": ["gone_tool", "plan", "report", "submit_answer", "read_skill"],
                "disabled_skills": ["gone_skill", "period_digest"],
            },
            "qa_explore": {"disabled_tools": ["sh", "list_mails"]},
            "qa_typo": {"disabled_tools": ["list_mails"]},
        },
    )
    save_agent_tools(config, "qa_main", {"list_mails": False}, {})
    choice = load_tool_choice(config)
    assert choice.tools_off == {"qa_main": {"plan", "list_mails"}, "qa_explore": {"sh"}}
    assert choice.skills_off == {"period_digest"}
    assert "gone_tool" in config.get("qa.agents.qa_main.disabled_tools")
    assert "gone_skill" in config.get("qa.agents.qa_main.disabled_skills")
    assert config.get("qa.agents.qa_typo.disabled_tools") == ["list_mails"]


def test_partial_agent_updates_keep_both_changes(qa_store) -> None:
    from mailmgr.features.qa.settings import load_tool_choice, save_agent_tools

    config = qa_store.config
    save_agent_tools(config, "qa_main", {"list_unreplied": False}, {"period_digest": False})
    save_agent_tools(config, "qa_main", {"list_mails": False}, {})
    choice = load_tool_choice(config)
    assert choice.off("qa_main") == {"list_unreplied", "list_mails"}
    assert choice.skills_off == {"period_digest"}
    save_agent_tools(config, "qa_main", {"list_mails": True}, {"period_digest": True})
    choice = load_tool_choice(config)
    assert choice.off("qa_main") == {"list_unreplied"}
    assert not choice.skills_off


def test_required_tool_rejected(qa_store) -> None:
    from mailmgr.features.qa.settings import save_agent_tools

    with pytest.raises(ValueError, match="submit_answer"):
        save_agent_tools(qa_store.config, "qa_main", {"submit_answer": False}, {})
    with pytest.raises(KeyError):
        save_agent_tools(qa_store.config, "qa_unknown", {}, {})


def test_load_limits_ignores_agents(qa_store) -> None:
    from dataclasses import fields

    from mailmgr.features.qa.settings import Limits, load_limits, save_agent_tools

    save_agent_tools(qa_store.config, "qa_main", {"plan": False}, {})
    assert "agents" not in {f.name for f in fields(Limits)}
    load_limits(qa_store.config)


def _main_names(deps) -> list[str]:
    return [spec.name for spec in deps.llm.calls[0][2]]


def _choice(**off: set[str]):
    from mailmgr.features.qa.settings import ToolChoice

    skills = off.pop("skills", set())
    return ToolChoice({stage: frozenset(names) for stage, names in off.items()}, frozenset(skills))


def _submit():
    from .fakes import tool

    return tool("submit_answer", answer="", not_found=[])


def test_main_drops_disabled_tool() -> None:
    from dataclasses import replace

    from mailmgr.features.qa.domain.limits import Budget
    from mailmgr.features.qa.graph import run

    from .fakes import setup

    deps = replace(setup(_submit()), tools=_choice(qa_main={"list_unreplied", "sh"}))
    run("When?", deps=deps, budget=Budget(max_calls=1))
    assert _main_names(deps) == [n for n in MAIN_ORDER if n not in {"list_unreplied", "sh"}]


def test_explore_keeps_tool_disabled_only_in_main() -> None:
    from dataclasses import replace

    from mailmgr.features.qa import explore as explore_agent
    from mailmgr.features.qa.domain.ledger import Ledger
    from mailmgr.features.qa.domain.limits import Budget

    from .fakes import setup, tool

    def explore(choice):
        deps = replace(setup(tool("report", quotes=[], note="")), tools=choice)
        explore_agent.explore(
            "납품일", deps=deps, ledger=Ledger(), budget=Budget(), check_cancel=lambda: None
        )
        return [spec.name for spec in deps.llm.calls[0][2]]

    assert explore(_choice(qa_main={"sh"})) == ["sh", "ask_image", "find_attachment", "report"]
    assert explore(_choice(qa_explore={"sh", "report"})) == ["ask_image", "find_attachment", "report"]


def test_required_never_dropped() -> None:
    from dataclasses import replace

    from mailmgr.features.qa.domain.limits import Budget
    from mailmgr.features.qa.graph import run

    from .fakes import setup

    deps = replace(setup(_submit()), tools=_choice(qa_main={"submit_answer"}))
    run("When?", deps=deps, budget=Budget(max_calls=1))
    assert "submit_answer" in _main_names(deps)


def test_direct_mode_drops_search_variant() -> None:
    from mailmgr.features.qa.tools import main_specs

    names = [s.name for s in main_specs("direct", (), frozenset({"semantic_search"}))]
    assert "semantic_search" not in names and "recall" in names


def test_disabled_tool_call_is_rejected_and_turn_continues() -> None:
    from dataclasses import replace

    from mailmgr.features.qa.domain.limits import Budget
    from mailmgr.features.qa.graph import run

    from .fakes import setup, tool

    deps = replace(setup(tool("list_unreplied"), _submit()), tools=_choice(qa_main={"list_unreplied"}))
    result = run("When?", deps=deps, budget=Budget(max_calls=3))
    assert len(deps.llm.calls) >= 2
    assert result.answer is not None
    assert all(step.get("tool") != "list_unreplied" or step.get("error") for step in result.process["steps"])


def test_all_skills_off_removes_read_skill_and_catalog() -> None:
    from dataclasses import replace

    from mailmgr.features.qa.domain.limits import Budget
    from mailmgr.features.qa.graph import run

    from .fakes import setup

    deps = replace(setup(_submit()), skills=())
    run("When?", deps=deps, budget=Budget(max_calls=1))
    assert "read_skill" not in _main_names(deps)
    assert "스킬 목록" not in deps.llm.calls[0][1][0].content


def test_reinject_skips_disabled_skill() -> None:
    """이전 턴에 읽은 스킬을 껐으면 압축 뒤 본문도, read_skill로 다시 읽으라는 안내도 넣지 않는다."""
    from mailmgr.features.qa.skills import reinject

    assert reinject((), ("period_digest",), ratio=0.5) == []
    assert [m.content.splitlines()[1] for m in reinject((SKILL,), ("period_digest",), ratio=0.5)] == [
        "스킬 period_digest"
    ]


def test_evaluation_process_records_disabled_only_when_set(qa_store) -> None:
    from dataclasses import replace

    from mailmgr.features.qa.runner import QaRunner

    from .fakes import setup

    choice = _choice()
    runner = QaRunner(
        qa_store.data_dir,
        lambda _: replace(setup(_submit()), tools=choice),
        config=qa_store.config,
    )
    try:
        assert "disabled" not in runner.run_once("When?").process
        choice = _choice(qa_main={"sh", "plan"}, skills={"period_digest"})
        assert runner.run_once("When?").process["disabled"] == {
            "qa_main": ["plan", "sh"],
            "skills": ["period_digest"],
        }
    finally:
        runner.close()


def test_catalog_lists_agents_in_order() -> None:
    from mailmgr.features.qa.settings import ToolChoice
    from mailmgr.features.qa.tool_catalog import catalog

    agents = catalog((SKILL,), ToolChoice())
    assert [a["stage"] for a in agents] == ["qa_main", "qa_explore", "qa_semantic_search"]
    main, explore, search = agents
    assert [t["name"] for t in main["tools"]] == [*MAIN_ORDER[:-1], "recall", "read_skill", "submit_answer"]
    assert [s["name"] for s in main["skills"]] == ["period_digest"]
    assert main["skills"][0] == {
        "name": "period_digest",
        "description": "기간 정리",
        "body": "절차",
        "origin": "package",
        "invocation": "auto",
        "mode": None,
        "enabled": True,
    }
    assert explore["skills"] is None and [t["name"] for t in explore["tools"]] == [
        "sh",
        "ask_image",
        "find_attachment",
        "report",
    ]
    assert search["tools"] == [] and search["skills"] is None and search["note"]


def test_catalog_marks_required_and_notes() -> None:
    from mailmgr.features.qa.settings import ToolChoice
    from mailmgr.features.qa.tool_catalog import catalog

    main_agent, explore_agent, _ = catalog((SKILL,), ToolChoice())
    main = {t["name"]: t for t in main_agent["tools"]}
    assert main["submit_answer"]["required"] and not main["plan"]["required"]
    assert main["recall"]["note"] and main["read_skill"]["note"]
    assert main["read_skill"]["parameters"]["properties"]["name"]["enum"] == ["period_digest"]
    assert all(t["group"] == "builtin" for t in main.values())
    assert next(t["note"] for t in explore_agent["tools"] if t["name"] == "sh") == (
        "끄면 읽기·탐색이 메일 본문을 읽지 못합니다"
    )


def test_catalog_chars_match_native_and_enabled_flags() -> None:
    from mailmgr.features.qa.tool_catalog import catalog
    from mailmgr.features.qa.tools import MAIN_DEFINITIONS

    agents = catalog((SKILL,), _choice(qa_main={"plan", "submit_answer"}, skills={"period_digest"}))
    main = {t["name"]: t for t in agents[0]["tools"]}
    spec = MAIN_DEFINITIONS["list_mails"]
    assert main["list_mails"]["chars"] == len(json.dumps(spec.native(), ensure_ascii=False))
    assert main["list_mails"]["description"] == spec.description
    assert main["list_mails"]["parameters"] == spec.parameters
    assert not main["plan"]["enabled"] and main["submit_answer"]["enabled"]
    assert agents[0]["skills"][0]["enabled"] is False


@pytest.mark.parametrize("mode", ["grader", "direct"])
@pytest.mark.parametrize("skill_enabled", [True, False])
def test_catalog_matches_main_specs_for_mode_and_enabled_skills(mode, skill_enabled) -> None:
    from mailmgr.features.qa.tool_catalog import catalog
    from mailmgr.features.qa.tools import main_specs

    hidden = Skill("hidden_skill", "설명", "절차")
    skills_off = {hidden.name} if skill_enabled else {hidden.name, SKILL.name}
    choice = _choice(qa_main={"plan", "submit_answer"}, skills=skills_off)
    expected = main_specs(mode, (SKILL,) if skill_enabled else (), choice.off("qa_main"))
    tools = catalog((SKILL, hidden), choice, evidence_mode=mode)[0]["tools"]
    enabled = [tool for tool in tools if tool["enabled"]]
    assert [tool["name"] for tool in enabled] == [spec.name for spec in expected]
    assert sum(tool["chars"] for tool in enabled) == sum(
        len(json.dumps(spec.native(), ensure_ascii=False)) for spec in expected
    )
    for tool, spec in zip(enabled, expected, strict=True):
        assert (tool["description"], tool["parameters"]) == (spec.description, spec.parameters)
    by_name = {tool["name"]: tool for tool in tools}
    assert by_name["recall"]["available"] == (mode == "direct")
    assert by_name["recall"]["configured_enabled"] is True
    assert by_name["read_skill"]["available"] == skill_enabled
    assert by_name["read_skill"]["parameters"]["properties"]["name"]["enum"] == (
        [SKILL.name] if skill_enabled else []
    )


def test_save_keeps_names_the_screen_cannot_see(qa_store) -> None:
    """화면은 지금 있는 도구·스킬만 보내므로, 코드·폴더에서 잠시 빠진 이름은 저장할 때 남긴다."""
    from mailmgr.features.qa.settings import save_agent_tools

    qa_store.config.set(
        "qa.agents.qa_main",
        {"disabled_tools": ["gone_tool", "plan"], "disabled_skills": ["old_skill", "period_digest"]},
    )
    save_agent_tools(qa_store.config, "qa_main", {"plan": True, "sh": False}, {"period_digest": True})
    raw = qa_store.config.get("qa", {})["agents"]["qa_main"]
    assert raw == {"disabled_tools": ["gone_tool", "sh"], "disabled_skills": ["old_skill"]}
