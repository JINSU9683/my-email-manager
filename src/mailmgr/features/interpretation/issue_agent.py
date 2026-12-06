"""이슈 단위 스레드 카드 모델 호출: 도구 없는 한 번 호출과 LangGraph 갱신 에이전트.

이 모듈은 DB에 접근하지 않으며 features.qa를 import하지 않는다.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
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
    missing_request_mails,
    parse_payload,
    rename_duplicate_refs,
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
_ISSUE_PREFIX = re.compile(r"^I([1-9]\d*)(?:-[1-9]\d*)?$")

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
    first_simulation: Simulation | None = None
    first_changes: tuple[Mapping[str, Any], ...] = ()
    missing_requests: tuple[int, ...] = ()
    first_missing_requests: tuple[int, ...] = ()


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


def _format_change_error(err: ChangeError, changes: Sequence[Mapping[str, Any]]) -> str:
    change = changes[err.index] if 0 <= err.index < len(changes) else None
    op = change.get("op") if isinstance(change, Mapping) else None
    meta: list[str] = [f"op={op if op is not None else '?'}"]
    if err.mail is not None:
        meta.append(f"mail={err.mail}")
    if err.quote is not None:
        meta.append(f'quote="{err.quote}"')
    return f"changes[{err.index}] ({', '.join(meta)}): {err.reason}"


def _extract_issue_no(ref: Any, temp_map: Mapping[str, str]) -> int | None:
    if not isinstance(ref, str):
        return None
    resolved = temp_map.get(ref.strip(), ref.strip())
    match = _ISSUE_PREFIX.match(resolved)
    return int(match.group(1)) if match else None


def _error_hint(
    err: ChangeError,
    change: Mapping[str, Any] | None,
    sim: Simulation,
    temp_map: Mapping[str, str],
) -> str | None:
    issues_by_no = {issue.no: issue for issue in sim.card.issues}
    all_issue_nos = ", ".join(f"I{issue.no}" for issue in sim.card.issues)

    if err.reason.startswith("열린 항목이 남아 있어 이슈를 닫을 수 없다:"):
        items_str = err.reason.split(":", 1)[1].strip()
        open_ino: int | None = None
        if isinstance(change, Mapping):
            open_ino = _extract_issue_no(change.get("issue"), temp_map)
        if open_ino is None and items_str:
            open_ino = _extract_issue_no(items_str.split(",")[0].strip(), temp_map)
        issue_label = f"I{open_ino}" if open_ino is not None else "해당 이슈"
        return (
            f"  안내: {issue_label}에 열린 항목 {items_str}이 남아 있다. "
            "근거가 있으면 먼저 done/resolved/cancelled로 바꾸고, 없으면 이슈를 열린 채 둔다."
        )

    if err.reason.startswith("닫힌 이슈"):
        ino: int | None = None
        if isinstance(change, Mapping):
            ino = _extract_issue_no(change.get("issue"), temp_map) or _extract_issue_no(
                change.get("item"), temp_map
            )
        if ino is not None and ino in issues_by_no:
            target = issues_by_no[ino]
            return (
                f"  안내: I{target.no}의 현재 상태는 {target.status}입니다. "
                "같은 목록에서 먼저 open으로 다시 열거나 새 이슈로 만드세요."
            )
        return "  안내: 닫힌 이슈입니다. 같은 목록에서 먼저 open으로 다시 열거나 새 이슈로 만드세요."

    if err.reason in ("없는 항목 번호", "잘못된 항목 번호", "항목 번호가 비어 있다"):
        item_ino: int | None = None
        if isinstance(change, Mapping):
            for key in ("item", "replaces", "issue"):
                item_ino = _extract_issue_no(change.get(key), temp_map)
                if item_ino is not None:
                    break
            if item_ino is None and isinstance(change.get("items"), list):
                for row in change["items"]:
                    if isinstance(row, Mapping):
                        item_ino = _extract_issue_no(row.get("replaces"), temp_map)
                        if item_ino is not None:
                            break
        if item_ino is not None and item_ino in issues_by_no:
            target = issues_by_no[item_ino]
            if target.items:
                item_nos = ", ".join(f"I{target.no}-{it.no}" for it in target.items)
                return f"  안내: I{target.no}의 실제 항목 번호 목록: {item_nos}"
            return f"  안내: I{target.no}에는 아직 항목이 없습니다."
        if all_issue_nos:
            return f"  안내: 현재 이슈 번호 목록: {all_issue_nos}"
        return "  안내: 현재 카드에 이슈가 없습니다."

    if err.reason in ("없는 이슈 번호", "잘못된 이슈 번호", "이슈 번호가 비어 있다"):
        if all_issue_nos:
            return f"  안내: 현재 이슈 번호 목록: {all_issue_nos}"
        return "  안내: 현재 카드에 이슈가 없습니다."

    return None


def _retry_prompt(
    changes: Sequence[Mapping[str, Any]],
    sim: Simulation,
    *,
    missing_requests: tuple[int, ...] = (),
    tools: bool,
) -> str:
    temp_map = dict(sim.temp_refs)
    err_indices = {err.index for err in sim.errors}
    dependents: dict[int, list[ChangeError]] = {}
    roots: list[ChangeError] = []
    for err in sim.errors:
        if err.cause_index is not None and err.cause_index in err_indices:
            dependents.setdefault(err.cause_index, []).append(err)
        else:
            roots.append(err)

    lines: list[str] = []
    if roots:
        lines.append("이전 변경 목록 중 아래 항목이 검증을 통과하지 못했습니다:")
        for err in roots:
            lines.append(f"- {_format_change_error(err, changes)}")
            change = changes[err.index] if 0 <= err.index < len(changes) else None
            hint = _error_hint(err, change if isinstance(change, Mapping) else None, sim, temp_map)
            if hint is not None:
                lines.append(hint)
            if err.index in dependents:
                lines.append(f"  changes[{err.index}]를 고치면 함께 다시 보내야 하는 변경:")
                for dep in dependents[err.index]:
                    lines.append(f"  - {_format_change_error(dep, changes)}")
    if missing_requests:
        lines.append("요청 메일 대조 확인:")
        for n in missing_requests:
            lines.append(
                f"- 메일 [{n}]을 request로 분류했지만 그 메일을 근거로 한 action·open_point가 없다. "
                "요청이면 항목을 추가하고, 이미 이행됐으면 이어서 상태도 바꾼다. "
                "기존 항목의 독촉이면 새로 만들지 않아도 된다."
            )
    if sim.temp_refs:
        mapping = ", ".join(f"{tmp}={official}" for tmp, official in sim.temp_refs)
        lines.append(f"이미 통과한 임시 번호 대응(정식 번호를 쓰세요): {mapping}")
    if roots and missing_requests:
        lines.append(
            "이미 통과한 변경은 다시 쓰지 말고, 위 실패 항목 수정과 누락된 요청 항목 추가만 담아 "
            "summary와 changes만 제출하세요(mails 불필요)."
        )
    elif missing_requests:
        lines.append(
            "이미 통과한 변경은 다시 쓰지 말고, 누락된 요청 항목(추가할 항목이 없으면 빈 changes: [])과 "
            "summary만 제출하세요(mails 불필요)."
        )
    else:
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
    sim1_final = replace(sim1, card=replace(sim1.card, summary=payload1.summary))
    missing1 = missing_request_mails(sim1_final.card, payload1.mails)
    if not sim1.errors and not missing1:
        return StepOutput(payload1, sim1_final, (detached1,), lookups=0, returned=False)

    err_idx = {err.index for err in sim1.errors}
    valid1 = tuple(c for i, c in enumerate(payload1.changes) if i not in err_idx)
    retry_msg = HumanMessage(
        _retry_prompt(payload1.changes, sim1_final, missing_requests=missing1, tools=False)
    )
    detached2 = gateway.prepare(
        ISSUE_STAGE,
        [initial_msg, AIMessage(detached1.result.text), retry_msg],
        validate=lambda text: parse_payload(text, ()),
        route=route,
    ).run_detached()
    runs = (detached1, detached2)
    if detached2.error is not None or detached2.result is None or detached2.result.status != "done":
        return StepOutput(
            payload1,
            sim1_final,
            runs,
            lookups=0,
            returned=True,
            first_simulation=sim1_final,
            first_changes=payload1.changes,
            missing_requests=missing1,
            first_missing_requests=missing1,
        )

    payload2 = parse_payload(detached2.result.text, ())
    rewritten2 = rename_duplicate_refs(payload2.changes, {tmp for tmp, _ in sim1_final.temp_refs})
    combined = (*valid1, *rewritten2)
    sim2 = simulate(step.card, combined, members_map, allowed)
    final_payload = Payload(payload2.summary, payload1.mails, combined)
    final_sim = replace(sim2, card=replace(sim2.card, summary=payload2.summary))
    missing2 = missing_request_mails(final_sim.card, payload1.mails)
    return StepOutput(
        final_payload,
        final_sim,
        runs,
        lookups=0,
        returned=True,
        first_simulation=sim1_final,
        first_changes=payload1.changes,
        missing_requests=missing2,
        first_missing_requests=missing1,
    )


class _AgentState(TypedDict):
    messages: list[BaseMessage]
    lookups: int
    submitted: Payload | None
    first_payload: Payload | None
    first_valid_changes: tuple[Mapping[str, Any], ...]
    first_simulation: Simulation | None
    first_missing_requests: tuple[int, ...]
    missing_requests: tuple[int, ...]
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
                    "missing_requests": state["first_missing_requests"],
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
                        "missing_requests": state["first_missing_requests"],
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
                    "missing_requests": state["first_missing_requests"],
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
            sim1_final = replace(sim1, card=replace(sim1.card, summary=payload.summary))
            missing1 = missing_request_mails(sim1_final.card, payload.mails)
            err_idx = {err.index for err in sim1.errors}
            valid1 = tuple(c for i, c in enumerate(payload.changes) if i not in err_idx)
            return {
                "first_payload": payload,
                "first_valid_changes": valid1,
                "first_simulation": sim1_final,
                "first_missing_requests": missing1,
                "missing_requests": missing1,
                "simulation": sim1_final,
                "next_action": "retry" if (sim1.errors or missing1) else "end",
            }
        first_payload = state["first_payload"]
        first_sim = state["first_simulation"]
        if first_payload is None:
            return {"next_action": "end"}
        taken = {tmp for tmp, _ in first_sim.temp_refs} if first_sim is not None else set()
        rewritten2 = rename_duplicate_refs(payload.changes, taken)
        combined = (*state["first_valid_changes"], *rewritten2)
        sim2 = simulate(step.card, combined, members_map, allowed)
        final_payload = Payload(payload.summary, first_payload.mails, combined)
        final_sim = replace(sim2, card=replace(sim2.card, summary=payload.summary))
        missing2 = missing_request_mails(final_sim.card, first_payload.mails)
        return {
            "submitted": final_payload,
            "simulation": final_sim,
            "missing_requests": missing2,
            "next_action": "end",
        }

    def retry_node(state: _AgentState) -> dict[str, Any]:
        sim = state["first_simulation"] or state["simulation"]
        first_payload = state["first_payload"]
        changes = first_payload.changes if first_payload is not None else ()
        messages = list(state["messages"])
        if sim is not None:
            messages.append(
                HumanMessage(
                    _retry_prompt(
                        changes,
                        sim,
                        missing_requests=state["first_missing_requests"],
                        tools=True,
                    )
                )
            )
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
        "first_missing_requests": (),
        "missing_requests": (),
        "simulation": None,
        "returned": False,
        "runs": [],
        "last_tool_calls": (),
        "next_action": "agent",
    }
    final = graph.invoke(initial, {"recursion_limit": 64})
    first_payload = final["first_payload"]
    return StepOutput(
        payload=final["submitted"],
        simulation=final["simulation"],
        runs=tuple(final["runs"]),
        lookups=final["lookups"],
        returned=final["returned"],
        first_simulation=final["first_simulation"] if final["returned"] else None,
        first_changes=first_payload.changes if final["returned"] and first_payload is not None else (),
        missing_requests=final["missing_requests"],
        first_missing_requests=final["first_missing_requests"] if final["returned"] else (),
    )
