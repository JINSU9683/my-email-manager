"""이슈 단위 스레드 카드 모델 호출: 도구 없는 한 번 호출과 LangGraph 갱신 에이전트.

이 모듈은 DB에 접근하지 않으며 features.qa를 import하지 않는다.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any, TypedDict

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from langgraph.graph import END, START, StateGraph

from mailmgr.core.llm import LlmGateway, load_endpoint, load_stage
from mailmgr.core.llm.gateway import DetachedResult
from mailmgr.core.llm.tools import ToolCall, ToolSpec, history_message, json_instruction
from mailmgr.core.markdown.excerpt import split_sentences
from mailmgr.features.interpretation.domain.issue_card import (
    ACTIVE_ISSUE_STATUSES,
    ChangeError,
    Issue,
    IssueCard,
    Payload,
    Simulation,
    parse_payload,
    simulate,
)
from mailmgr.features.interpretation.domain.issue_input import (
    CARD_SHARE_RATIO,
    NEW_SHARE_RATIO,
    SHORT_RATIO,
    mail_block,
    render_card,
    render_new,
)
from mailmgr.features.interpretation.domain.thread_card import MAX_PEOPLE, Member, wrap

ISSUE_STAGE = "thread_card_issues"
LOOKUP_LIMIT, CONTEXT_STOP = 8, 0.75
TOOL_LIMITS = {"read_mail": 3000, "search_thread": 2000, "closed_issue": 2500}

_REMINDER_JSON = (
    "JSON 객체 하나만 답한다. summary(1~200자), mails(이번 새 메일 번호마다 한 줄), changes를 쓴다."
)
_REMINDER_TOOLS = "필요할 때만 조회 도구를 부르고, 정리가 끝나면 반드시 submit_changes 도구를 호출해 끝낸다."
_ISSUE_REF = re.compile(r"^I([1-9]\d*)$")

READ_MAIL_TOOL = ToolSpec(
    name="read_mail",
    description=(
        "지금 묶음까지의 스레드 메일 하나(번호 n)의 새 본문·날짜·보낸 사람·받는 사람·"
        "회신 대상·내가 보냄·파일 해석을 읽는다."
    ),
    parameters={
        "type": "object",
        "properties": {"n": {"type": "integer", "description": "메일 번호"}},
        "required": ["n"],
    },
)
SEARCH_THREAD_TOOL = ToolSpec(
    name="search_thread",
    description="지금 묶음까지의 스레드 제목·새 본문·파일 해석에서 낱말로 일치하는 문장을 찾는다.",
    parameters={
        "type": "object",
        "properties": {"words": {"type": "string", "description": "찾을 낱말"}},
        "required": ["words"],
    },
)
CLOSED_ISSUE_TOOL = ToolSpec(
    name="closed_issue",
    description="해결·취소된 이슈 하나의 세부 전체(상태 이력, 모든 항목과 대체 관계, 근거 번호)를 조회한다.",
    parameters={
        "type": "object",
        "properties": {"issue": {"type": "string", "description": "이슈 번호(예: I1)"}},
        "required": ["issue"],
    },
)
SUBMIT_TOOL = ToolSpec(
    name="submit_changes",
    description="요약(summary), 새 메일 한 줄(mails), 변경 목록(changes)을 제출하고 갱신을 끝낸다.",
    parameters={
        "type": "object",
        "properties": {
            "summary": {"type": "string"},
            "mails": {"type": "array", "items": {"type": "object"}},
            "changes": {"type": "array", "items": {"type": "object"}},
        },
        "required": ["summary", "changes"],
    },
)
ALL_TOOLS = (READ_MAIL_TOOL, SEARCH_THREAD_TOOL, CLOSED_ISSUE_TOOL, SUBMIT_TOOL)
SUBMIT_ONLY_TOOLS = (SUBMIT_TOOL,)


@dataclass(frozen=True)
class StepInput:
    thread_id: int
    title: str
    people: tuple[str, ...]
    card: IssueCard
    lines: tuple[tuple[int, str, str], ...]
    visible: tuple[Member, ...]
    new: tuple[Member, ...]
    use_tools: bool
    data_budget: int


@dataclass(frozen=True)
class StepOutput:
    payload: Payload | None
    simulation: Simulation | None
    runs: tuple[DetachedResult, ...]
    lookups: int
    returned: bool


def data_budget(gateway: LlmGateway, *, tools: bool) -> int:
    """게이트웨이 입력 예산에서 지시문·재시도·도구 정의·감싸는 글을 뺀 자료 예산."""
    st = load_stage(gateway.config, ISSUE_STAGE)
    total = gateway.input_chars(ISSUE_STAGE)
    reminder = _REMINDER_TOOLS if tools else _REMINDER_JSON
    fixed = len(st.system_prompt or "") + len(st.retry_prompt or "") + len(wrap("", reminder))
    if tools:
        fixed += max(len(json_instruction(ALL_TOOLS, cli=False)), len(json_instruction(ALL_TOOLS, cli=True)))
    return max(0, total - fixed)


def _keep_ns(card: IssueCard) -> set[int]:
    ns: set[int] = set()
    for issue in card.issues:
        if issue.status not in ACTIVE_ISSUE_STATUSES:
            continue
        ns.add(issue.evidence.n)
        ns.add(issue.opened_n)
        for h in issue.history:
            ns.add(h.evidence.n)
        for item in issue.items:
            ns.add(item.evidence.n)
            if item.state_evidence is not None:
                ns.add(item.state_evidence.n)
    return ns


def _initial_prompt(step: StepInput) -> str:
    header = f"스레드 제목: {step.title}\n참여자: {', '.join(step.people[:MAX_PEOPLE])}"
    parts: list[str] = [header]
    has_card = bool(step.card.summary or step.card.issues or step.lines)
    if has_card:
        card_share = int(step.data_budget * CARD_SHARE_RATIO)
        parts.append("## 현재 카드\n" + render_card(step.card, step.lines, _keep_ns(step.card), card_share))
        new_share = int(step.data_budget * NEW_SHARE_RATIO)
    else:
        ratio = SHORT_RATIO if not step.use_tools else NEW_SHARE_RATIO
        new_share = int(step.data_budget * ratio)
    parts.append("## 새 메일 묶음\n" + render_new(step.new, new_share))
    reminder = _REMINDER_TOOLS if step.use_tools else _REMINDER_JSON
    return wrap("\n\n".join(parts), reminder)


def _retry_prompt(errors: tuple[ChangeError, ...], *, tools: bool) -> str:
    lines = ["이전 변경 목록 중 아래 항목이 검증을 통과하지 못했습니다:"]
    for err in errors:
        lines.append(f"- changes[{err.index}]: {err.reason}")
    lines.append(
        "이미 통과한 변경은 다시 쓰지 말고, 위 실패 항목만 고쳐서 summary와 changes만 제출하세요"
        "(mails 불필요)."
    )
    if tools:
        lines.append("반드시 submit_changes 도구를 호출해 끝내세요.")
    else:
        lines.append("JSON 객체 하나만 출력하세요.")
    return "\n".join(lines)


def _cap(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    marker = "\n(잘림)"
    if limit <= len(marker):
        return marker[:limit]
    return text[: limit - len(marker)] + marker


def _render_closed_detail(issue: Issue, links: frozenset[tuple[int, int]]) -> str:
    related = sorted(b if a == issue.no else a for a, b in links if issue.no in (a, b))
    out = [
        f"[I{issue.no}] {issue.title} ({issue.status})",
        f"판단: {issue.judgment} [#{issue.evidence.n}]",
    ]
    if related:
        out.append("관련 이슈: " + ", ".join(f"I{r}" for r in related))
    if issue.history:
        out.append("상태 이력:")
        for h in issue.history:
            out.append(f"- {h.at} {h.status}: {h.reason} [#{h.evidence.n}]")
    if issue.items:
        out.append("항목:")
        for item in issue.items:
            extras: list[str] = []
            if item.owner:
                extras.append(f"담당:{item.owner}")
            if item.due:
                extras.append(f"기한:{item.due}")
            if item.direction:
                extras.append(f"방향:{item.direction}")
            if item.state:
                extras.append(f"상태:{item.state}")
            if item.replaces is not None:
                extras.append(f"대체:I{item.replaces[0]}-{item.replaces[1]}")
            meta = f" ({', '.join(extras)})" if extras else ""
            out.append(f"- I{issue.no}-{item.no} [{item.kind}]{meta} {item.text} [#{item.evidence.n}]")
    return "\n".join(out)


def _run_tool(call: ToolCall, step: StepInput, visible_map: Mapping[int, Member]) -> str:
    if call.name == "read_mail":
        n = call.args.get("n")
        if type(n) is not int or n not in visible_map:
            return "없는 메일 번호입니다."
        member = visible_map[n]
        text = mail_block(member, member.body or member.source)
        return _cap(text, TOOL_LIMITS["read_mail"])

    if call.name == "search_thread":
        raw_words = call.args.get("words")
        if not isinstance(raw_words, str) or not raw_words.strip():
            return "검색어가 비어 있습니다."
        query = "".join(raw_words.casefold().split())
        hits: list[str] = []
        if query in "".join(step.title.casefold().split()):
            hits.append(f"[제목] {step.title}")
        for member in step.visible:
            for start, end in split_sentences(member.source):
                sentence = member.source[start:end].strip()
                if sentence and query in "".join(sentence.casefold().split()):
                    hits.append(f"[#{member.n}] {sentence}")
            for fname, desc in member.files:
                if query in "".join(f"{fname} {desc}".casefold().split()):
                    hits.append(f"[#{member.n} 파일:{fname}] {desc}")
        if not hits:
            return "일치하는 내용이 없습니다."
        return _cap("\n".join(hits), TOOL_LIMITS["search_thread"])

    if call.name == "closed_issue":
        raw_issue = call.args.get("issue")
        if not isinstance(raw_issue, str):
            return "이슈 번호 형식이 잘못되었습니다."
        match = _ISSUE_REF.match(raw_issue.strip())
        if not match:
            return "이슈 번호 형식이 잘못되었습니다."
        ino = int(match.group(1))
        target = next((i for i in step.card.issues if i.no == ino), None)
        if target is None:
            return "없는 이슈 번호입니다."
        if target.status in ACTIVE_ISSUE_STATUSES:
            return f"I{ino}은(는) 닫힌 이슈가 아닙니다(현재 카드에 전체 세부가 이미 들어 있습니다)."
        return _cap(_render_closed_detail(target, step.card.links), TOOL_LIMITS["closed_issue"])

    return "알 수 없는 도구입니다."


def _message_chars(messages: list[BaseMessage]) -> int:
    total = 0
    for msg in messages:
        if isinstance(msg.content, str):
            total += len(msg.content)
        else:
            total += len(str(msg.content))
    return total


def run_once(gateway: LlmGateway, step: StepInput) -> StepOutput:
    """도구 없이 JSON 응답으로 한 번 호출한다. 틀린 변경이 있으면 한 번 되돌린다."""
    st = load_stage(gateway.config, ISSUE_STAGE)
    ep = load_endpoint(gateway.config, st.endpoint)
    route = (replace(st, response_format="json"), ep)

    new_ns = [m.n for m in step.new]
    members_map = {m.n: m for m in step.visible}
    allowed = set(members_map)
    initial_msg = HumanMessage(_initial_prompt(step))

    detached1 = gateway.prepare(
        ISSUE_STAGE,
        [initial_msg],
        validate=lambda text: parse_payload(text, new_ns),
        route=route,
    ).run_detached()
    if detached1.error is not None or detached1.result is None or detached1.result.status != "done":
        return StepOutput(None, None, (detached1,), lookups=0, returned=False)

    payload1 = parse_payload(detached1.result.text, new_ns)
    sim1 = simulate(step.card, payload1.changes, members_map, allowed)
    sim1_final = Simulation(replace(sim1.card, summary=payload1.summary), sim1.errors, sim1.applied)
    if not sim1.errors:
        return StepOutput(payload1, sim1_final, (detached1,), lookups=0, returned=False)

    err_idx = {err.index for err in sim1.errors}
    valid1 = tuple(c for i, c in enumerate(payload1.changes) if i not in err_idx)
    retry_msg = HumanMessage(_retry_prompt(sim1.errors, tools=False))
    detached2 = gateway.prepare(
        ISSUE_STAGE,
        [initial_msg, AIMessage(detached1.result.text), retry_msg],
        validate=lambda text: parse_payload(text, ()),
        route=route,
    ).run_detached()
    runs = (detached1, detached2)
    if detached2.error is not None or detached2.result is None or detached2.result.status != "done":
        return StepOutput(payload1, sim1_final, runs, lookups=0, returned=True)

    payload2 = parse_payload(detached2.result.text, ())
    combined = (*valid1, *payload2.changes)
    sim2 = simulate(step.card, combined, members_map, allowed)
    final_payload = Payload(payload2.summary, payload1.mails, combined)
    final_sim = Simulation(replace(sim2.card, summary=payload2.summary), sim2.errors, sim2.applied)
    return StepOutput(final_payload, final_sim, runs, lookups=0, returned=True)


class _AgentState(TypedDict):
    messages: list[BaseMessage]
    lookups: int
    submitted: Payload | None
    first_payload: Payload | None
    first_valid_changes: tuple[Mapping[str, Any], ...]
    first_simulation: Simulation | None
    simulation: Simulation | None
    returned: bool
    runs: list[DetachedResult]
    last_tool_calls: tuple[ToolCall, ...]
    next_action: str


def run_agent(gateway: LlmGateway, step: StepInput) -> StepOutput:
    """LangGraph StateGraph로 조회·제출·시험 적용·1회 되돌림을 수행한다."""
    new_ns = [m.n for m in step.new]
    members_map = {m.n: m for m in step.visible}
    allowed = set(members_map)
    context_limit = int(step.data_budget * CONTEXT_STOP)

    def agent_node(state: _AgentState) -> dict[str, Any]:
        messages = list(state["messages"])
        runs = list(state["runs"])
        lookups = state["lookups"]
        returned = state["returned"]
        submit_only = returned or lookups >= LOOKUP_LIMIT or _message_chars(messages) >= context_limit
        tools = SUBMIT_ONLY_TOOLS if submit_only else ALL_TOOLS

        detached = gateway.prepare(ISSUE_STAGE, messages, validate=None, tools=tools).run_detached()
        runs.append(detached)

        if detached.error is not None or detached.result is None or detached.result.status != "done":
            if returned and state["first_payload"] is not None:
                return {
                    "runs": runs,
                    "submitted": state["first_payload"],
                    "simulation": state["first_simulation"],
                    "last_tool_calls": (),
                    "next_action": "end",
                }
            return {
                "runs": runs,
                "submitted": None,
                "simulation": None,
                "last_tool_calls": (),
                "next_action": "end",
            }

        res = detached.result
        expected_ns: list[int] | tuple[()] = () if returned else new_ns

        submit_call = next((c for c in res.tool_calls if c.name == "submit_changes"), None)
        if submit_call is not None:
            try:
                payload = parse_payload(submit_call.args, expected_ns)
            except ValueError as exc:
                if returned and state["first_payload"] is not None:
                    return {
                        "runs": runs,
                        "submitted": state["first_payload"],
                        "simulation": state["first_simulation"],
                        "last_tool_calls": (),
                        "next_action": "end",
                    }
                if submit_only:
                    return {
                        "runs": runs,
                        "submitted": None,
                        "simulation": None,
                        "last_tool_calls": (),
                        "next_action": "end",
                    }
                messages.append(history_message(res.message, (submit_call,)))
                messages.append(
                    ToolMessage(
                        content=f"submit_changes 형식 오류({exc}). 형식에 맞춰 다시 제출하세요.",
                        tool_call_id=submit_call.id,
                        name="submit_changes",
                    )
                )
                return {
                    "messages": messages,
                    "runs": runs,
                    "lookups": lookups + 1,
                    "last_tool_calls": (),
                    "next_action": "agent",
                }
            messages.append(history_message(res.message, (submit_call,)))
            messages.append(
                ToolMessage(content="제출을 받았습니다.", tool_call_id=submit_call.id, name="submit_changes")
            )
            return {
                "messages": messages,
                "runs": runs,
                "submitted": payload,
                "last_tool_calls": (),
                "next_action": "check",
            }

        if res.tool_calls:
            messages.append(history_message(res.message, res.tool_calls))
            return {
                "messages": messages,
                "runs": runs,
                "last_tool_calls": res.tool_calls,
                "next_action": "tools",
            }

        # 도구 호출 없이 글을 낸 경우: JSON으로 읽히면 제출로 보고, 실패하면 안내 후 조회 1회로 센다.
        try:
            payload = parse_payload(res.text, expected_ns)
        except ValueError:
            if returned and state["first_payload"] is not None:
                return {
                    "runs": runs,
                    "submitted": state["first_payload"],
                    "simulation": state["first_simulation"],
                    "last_tool_calls": (),
                    "next_action": "end",
                }
            if submit_only:
                return {
                    "runs": runs,
                    "submitted": None,
                    "simulation": None,
                    "last_tool_calls": (),
                    "next_action": "end",
                }
            messages.append(AIMessage(content=res.text))
            messages.append(
                HumanMessage("형식이 맞지 않습니다. 반드시 submit_changes 도구를 호출해 끝내세요.")
            )
            return {
                "messages": messages,
                "runs": runs,
                "lookups": lookups + 1,
                "last_tool_calls": (),
                "next_action": "agent",
            }

        messages.append(AIMessage(content=res.text))
        return {
            "messages": messages,
            "runs": runs,
            "submitted": payload,
            "last_tool_calls": (),
            "next_action": "check",
        }

    def tools_node(state: _AgentState) -> dict[str, Any]:
        messages = list(state["messages"])
        calls = state["last_tool_calls"]
        for call in calls:
            result = _run_tool(call, step, members_map)
            messages.append(ToolMessage(content=result, tool_call_id=call.id, name=call.name))
        return {
            "messages": messages,
            "lookups": state["lookups"] + len(calls),
            "last_tool_calls": (),
        }

    def check_node(state: _AgentState) -> dict[str, Any]:
        payload = state["submitted"]
        if payload is None:
            return {"next_action": "end"}
        if not state["returned"]:
            sim1 = simulate(step.card, payload.changes, members_map, allowed)
            sim1_final = Simulation(replace(sim1.card, summary=payload.summary), sim1.errors, sim1.applied)
            err_idx = {err.index for err in sim1.errors}
            valid1 = tuple(c for i, c in enumerate(payload.changes) if i not in err_idx)
            return {
                "first_payload": payload,
                "first_valid_changes": valid1,
                "first_simulation": sim1_final,
                "simulation": sim1_final,
                "next_action": "retry" if sim1.errors else "end",
            }
        first_payload = state["first_payload"]
        if first_payload is None:
            return {"next_action": "end"}
        combined = (*state["first_valid_changes"], *payload.changes)
        sim2 = simulate(step.card, combined, members_map, allowed)
        final_payload = Payload(payload.summary, first_payload.mails, combined)
        final_sim = Simulation(replace(sim2.card, summary=payload.summary), sim2.errors, sim2.applied)
        return {
            "submitted": final_payload,
            "simulation": final_sim,
            "next_action": "end",
        }

    def retry_node(state: _AgentState) -> dict[str, Any]:
        sim = state["simulation"]
        errors = sim.errors if sim is not None else ()
        messages = list(state["messages"])
        messages.append(HumanMessage(_retry_prompt(errors, tools=True)))
        return {
            "messages": messages,
            "returned": True,
            "submitted": None,
        }

    builder: StateGraph[_AgentState] = StateGraph(_AgentState)
    builder.add_node("agent", agent_node)
    builder.add_node("tools", tools_node)
    builder.add_node("check", check_node)
    builder.add_node("retry", retry_node)

    builder.add_edge(START, "agent")
    builder.add_conditional_edges(
        "agent",
        lambda state: state["next_action"],
        {"tools": "tools", "check": "check", "agent": "agent", "end": END},
    )
    builder.add_edge("tools", "agent")
    builder.add_conditional_edges(
        "check",
        lambda state: state["next_action"],
        {"retry": "retry", "end": END},
    )
    builder.add_edge("retry", "agent")

    graph = builder.compile()
    initial: _AgentState = {
        "messages": [HumanMessage(_initial_prompt(step))],
        "lookups": 0,
        "submitted": None,
        "first_payload": None,
        "first_valid_changes": (),
        "first_simulation": None,
        "simulation": None,
        "returned": False,
        "runs": [],
        "last_tool_calls": (),
        "next_action": "agent",
    }
    final = graph.invoke(initial, {"recursion_limit": 64})
    return StepOutput(
        payload=final["submitted"],
        simulation=final["simulation"],
        runs=tuple(final["runs"]),
        lookups=final["lookups"],
        returned=final["returned"],
    )
