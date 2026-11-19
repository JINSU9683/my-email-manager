"""메인의 제출·한도·검증 경로를 코드로 강제하는 StateGraph."""

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, TypedDict

from langchain_core.messages import BaseMessage, HumanMessage, ToolMessage
from langgraph.graph import END, START, StateGraph

from mailmgr.core.llm.defaults import package_prompt
from mailmgr.core.llm.tools import ToolCall, history_message
from mailmgr.features.qa.compact import compact, message_chars, trim_messages
from mailmgr.features.qa.coverage import (
    COVERAGE_MIN_S,
    MAX_LISTED,
    PART_CHARS,
    coverage_correction,
    uncovered_parts,
)
from mailmgr.features.qa.domain.answer import Answer, Draft, Unit, compose, parse_draft
from mailmgr.features.qa.domain.context import Turn, history_text
from mailmgr.features.qa.domain.ledger import Ledger
from mailmgr.features.qa.domain.limits import Budget
from mailmgr.features.qa.ports import Deps, QaLlm, TokenUsage
from mailmgr.features.qa.reader import row_header
from mailmgr.features.qa.tools import MAIN_TOOLS, SUBMIT, Executor, bounded, text_call, validate_call
from mailmgr.features.qa.verify import VerificationKey, verification_key, verify


@dataclass(frozen=True)
class RunResult:
    answer: Answer
    ledger: Ledger
    process: dict[str, Any]
    main_calls: int
    llm_calls: int
    research_count: int
    summary: str = ""
    summary_upto_seq: int = 0
    # 러너가 채운다: 이 실행이 쓴 모델 토큰 누적(실패한 시도 포함).
    tokens: TokenUsage = field(default_factory=TokenUsage)


@dataclass(frozen=True)
class _Submission:
    draft: Draft
    markdown: str | None  # None은 마무리에서도 유효한 제출을 받지 못한 경우다.
    not_found: tuple[str, ...] = ()


_MISSING_SUBMISSION = _Submission(Draft((), ()), None)


@dataclass(frozen=True)
class _Verified:
    submission: _Submission
    keep: tuple[int, ...]
    unsupported: tuple[Unit, ...]
    round: int


class _State(TypedDict):
    messages: list[BaseMessage]
    pending: tuple[ToolCall, ...]
    submission: _Submission | None
    rejected: bool
    # 이번 턴에 답 점검을 했는지. 되돌림은 한 턴에 한 번이다.
    checked: bool
    final: bool
    verify_sent_back: bool
    first_verified: _Verified | None
    verify_cache: frozenset[VerificationKey]
    verified: _Verified | None
    result: RunResult | None


def _without_images(message: dict[str, Any]) -> dict[str, Any]:
    """상세 기록에 이미지 바이트(base64)를 쓰지 않는다. 이미지 자리만 남긴다."""
    content = message.get("content")
    if isinstance(content, list):
        message["content"] = [
            {"type": "image_url", "image_url": {"url": "(이미지 생략)"}}
            if isinstance(part, dict) and part.get("type") == "image_url"
            else part
            for part in content
        ]
    return message


class ObservedLlm:
    """서브 에이전트 호출까지 센다. 내용 기록은 옵트인 콜백에만 전달한다."""

    def __init__(self, llm: QaLlm, trace: Callable[[dict[str, Any]], None]) -> None:
        self.llm, self.trace, self.calls = llm, trace, 0

    def input_chars(self, stage: str) -> int:
        return self.llm.input_chars(stage)

    def usage(self) -> TokenUsage:
        return self.llm.usage()

    def call(self, stage: str, messages: Sequence[BaseMessage], **kwargs: Any) -> Any:
        self.calls += 1
        details = dict(
            kind="model",
            stage=stage,
            messages=[_without_images(m.model_dump()) for m in messages],
            tools=[t.native() for t in kwargs.get("tools") or ()],
        )
        try:
            result = self.llm.call(stage, messages, **kwargs)
        except Exception:
            self.trace(dict(**details, status="failed"))
            raise
        self.trace(
            dict(
                **details,
                status=result.status,
                response=result.text,
                tool_calls=[dict(id=c.id, name=c.name, args=c.args) for c in result.tool_calls],
            )
        )
        return result


def correction(unsourced: Sequence[str], numbers: Sequence[int]) -> str:
    """되돌려 보낼 때 번호가 없는 문장과 쓸 수 있는 번호를 알려 준다.

    작은 모델은 "출처 없는 단위가 있다"는 일반 안내만으로는 고치지 못한다.
    """
    quoted = "\n".join(f"- {text[:120]}" for text in unsourced[:5])
    available = ", ".join(f"[{n}]" for n in numbers) or "없음"
    return (
        "아래 문장 끝에 근거 번호가 없어 답변에 넣을 수 없습니다.\n"
        f"{quoted}\n"
        f"지금까지 받은 근거 번호: {available}\n"
        "그 문장을 뒷받침하는 근거 번호를 문장 끝에 붙이세요(예: 납품일은 11월 20일입니다 [1]). "
        "뒷받침하는 근거가 없는 문장은 빼고 not_found에 짧은 이름만 넣으세요. "
        "submit_answer로 다시 제출하세요."
    )


def _evidence_correction(checked: _Verified, numbers: Sequence[int]) -> str:
    listed = "\n".join(
        f"- {unit.text[:PART_CHARS]} ({', '.join(f'[{n}]' for n in unit.evidence)})"
        for unit in checked.unsupported[:MAX_LISTED]
    )
    submission = checked.submission
    supported = "\n".join(f"- {submission.draft.units[i].text}" for i in checked.keep) or "없음"
    available = ", ".join(f"[{n}]" for n in numbers) or "없음"
    missing = ", ".join(submission.not_found) or "없음"
    return (
        "인용한 근거가 이 문장을 받치지 않습니다.\n"
        f"{listed}\n"
        "받치지 않는 단위마다 ① 뒷받침하는 다른 근거 번호로 고치거나, "
        "② find_evidence·explore 등으로 근거를 다시 찾아 번호를 붙이세요. "
        "③ 찾을 수 없으면 그 단위를 빼고 not_found에 짧은 이름으로 넣으세요.\n"
        f"지금까지 받은 근거 번호: {available}\n"
        f"아래 단위는 근거가 뒷받침합니다. 그대로 넣으세요.\n{supported}\n"
        "고친 답은 submit_answer로 다시 제출하세요.\n"
        f"이전에 제출한 답:\n{submission.markdown}\n"
        f"이전 not_found: {missing}"
    )


def _after_agent(state: Mapping[str, Any]) -> str:
    return "verify" if state.get("submission") is not None else "finalize" if state.get("final") else "tools"


def _after_verify(state: Mapping[str, Any]) -> str:
    return "compose" if state.get("verified") is not None else "agent"


def build_graph(
    question: str,
    history: Sequence[Turn] = (),
    *,
    deps: Deps,
    budget: Budget,
    check_cancel: Callable[[], None],
    trace: Callable[[dict[str, Any]], None] = lambda _: None,
    summary: str = "",
    summary_upto_seq: int = 0,
) -> Any:
    ledger = Ledger()
    observed = ObservedLlm(deps.llm, trace)
    deps = replace(deps, llm=observed)
    executor = Executor(deps, ledger, budget, check_cancel)
    saved_summary, saved_seq = summary, summary_upto_seq
    base_chars = len(package_prompt("qa_main")) + len(
        json.dumps([t.native() for t in MAIN_TOOLS], ensure_ascii=False)
    )

    def guard() -> None:
        check_cancel()
        if budget.time_left(final=True) <= 0:
            raise TimeoutError("timeout")

    def prepare(state: _State) -> dict[str, Any]:
        nonlocal saved_summary, saved_seq
        guard()
        identity = deps.read.identity()
        now = datetime.now().astimezone()
        weekday = ("월", "화", "수", "목", "금", "토", "일")[now.weekday()]
        context = (
            f"오늘: {now.isoformat()} 요일: {weekday} PC 시간대: {now.tzname()}\n"
            f"사용자 이름: {identity.names} · 내 주소: {identity.addresses} "
            "(질문이 본인을 가리킬 때만 조건으로 쓴다)\n"
        )
        previous_turns: list[Turn] = []
        for turn in history:
            citations = turn.get("citations", ())
            if not isinstance(citations, (list, tuple)):
                citations = ()
            descriptors = []
            for citation in citations:
                if not isinstance(citation, Mapping):
                    continue
                descriptor = dict(citation)
                mid = descriptor.get("mail_id")
                rows = deps.read.rows([mid]) if type(mid) is int else []
                if rows:
                    descriptor["header"] = row_header(rows[0])
                descriptors.append(descriptor)
            previous_turns.append({**turn, "citations": descriptors})
        saved_summary, saved_seq = compact(
            previous_turns,
            llm=observed,
            budget=budget,
            check_cancel=guard,
            fixed_chars=base_chars + len(context) + len(question),
            summary=summary,
            summary_upto_seq=summary_upto_seq,
        )
        previous = history_text(previous_turns, summary=saved_summary, summary_upto_seq=saved_seq)
        return {"messages": [HumanMessage(context + "이전 대화:\n" + previous + "\n새 질문: " + question)]}

    def response(state: _State, *, final: bool) -> dict[str, Any]:
        guard()
        specs = (SUBMIT,) if final else MAIN_TOOLS
        reserve = len(package_prompt("qa_main")) + len(
            json.dumps([t.native() for t in specs], ensure_ascii=False)
        )
        messages = trim_messages(state["messages"], deps.llm.input_chars("qa_main") - reserve)
        if final:
            messages.append(
                HumanMessage(
                    "실행 한도에 도달했습니다. 지금까지의 근거로 submit_answer만 호출하세요. "
                    "근거가 없으면 빈 답을 제출하세요."
                )
            )
        if sum(message_chars(m) for m in messages) + reserve > deps.llm.input_chars("qa_main"):
            return {"final": True, "pending": (), "submission": _MISSING_SUBMISSION}
        try:
            result = deps.llm.call("qa_main", messages, tools=specs, time_left=budget.time_left(final=final))
        except TimeoutError:
            guard()
            if final and state["first_verified"] is not None:
                return {"final": True, "pending": (), "submission": _MISSING_SUBMISSION}
            if budget.time_left() > 0 or final:
                raise
            return {"final": final, "pending": (), "messages": messages}
        guard()
        pending = result.tool_calls if result.status == "done" else ()
        if result.status == "done" and not pending:
            # 로컬 모델이 도구 호출을 글로 쓴 경우: 인자 검사를 통과하는 한 개만 호출로 받는다.
            written = text_call(result.text, (s.name for s in specs))
            pending = (written,) if written else ()
        submitted = len(pending) == 1 and pending[0].name == "submit_answer"
        accepted: Draft | None = None
        if submitted:
            try:
                validate_call(pending[0])
                draft = parse_draft(pending[0].args["answer"], known=ledger.numbers)
                if draft.unsourced and not state["rejected"] and not final:
                    return {
                        "messages": [
                            *messages,
                            HumanMessage(correction(draft.unsourced, sorted(ledger.numbers))),
                        ],
                        "pending": (),
                        "rejected": True,
                    }
                accepted = draft
            except (ValueError, TypeError):
                pass
        if accepted is not None:
            args = pending[0].args
            not_found = tuple(args["not_found"])
            # 되돌려도 다시 낼 호출·시간이 있을 때만 한 턴에 한 번 점검한다.
            if (
                not final
                and not state["checked"]
                and not budget.exhausted
                and budget.time_left() >= COVERAGE_MIN_S
            ):
                started = budget.elapsed
                missing = uncovered_parts(
                    question,
                    args["answer"],
                    not_found,
                    llm=observed,
                    budget=budget,
                    check_cancel=guard,
                    plan=[text for text, _ in executor.plan],
                )
                sent_back = bool(missing)
                executor.steps.append(
                    dict(
                        tool="check_coverage",
                        uncovered=None if missing is None else len(missing),
                        sent_back=sent_back,
                        seconds=round(budget.elapsed - started, 3),
                    )
                )
                trace(
                    dict(
                        kind="tool",
                        name="check_coverage",
                        args={},
                        result=json.dumps(missing, ensure_ascii=False),
                    )
                )
                if missing:
                    return {
                        "messages": [
                            *messages,
                            HumanMessage(coverage_correction(missing, args["answer"], not_found)),
                        ],
                        "pending": (),
                        "checked": True,
                    }
            trace(dict(kind="tool", name="submit_answer", args=args, result="accepted"))
            return {
                "submission": _Submission(accepted, args["answer"], not_found),
                "messages": messages,
                "pending": (),
                "final": final,
                "checked": True,
            }
        if final:
            return {"final": True, "pending": (), "submission": _MISSING_SUBMISSION}
        if not pending or any(c.name == "submit_answer" for c in pending):
            return {
                "messages": [
                    *messages,
                    HumanMessage(
                        "도구는 글로 쓰지 말고 도구 호출로 부르세요. "
                        "근거가 더 필요하면 find_evidence 같은 도구를 호출하고, "
                        "답은 submit_answer 도구의 단독 호출로 내세요. 도구 인자를 확인하세요."
                    ),
                ],
                "pending": (),
            }
        # 앞에서부터 3개만 실행한다(Gemini는 첫 호출에 생각 서명을 둔다).
        pending = tuple(pending[:3])
        # 모델이 중복 ID를 보내도 메시지 쌍이 일치하게 로컬 ID를 부여한다.
        pending = tuple(replace(c, id=f"main-{budget.calls}-{i}") for i, c in enumerate(pending))
        # 표준 호출이면 모델이 돌려준 응답을 복사해 넣는다. 글로 쓴 호출(text_call)만 새로 만든다.
        ai = history_message(result.message if result.tool_calls else None, pending)
        return {"messages": [*messages, ai], "pending": pending}

    def agent(state: _State) -> dict[str, Any]:
        guard()
        if not budget.take_call():
            return {"final": True, "pending": ()}
        return response(state, final=False)

    def tools(state: _State) -> dict[str, Any]:
        messages = list(state["messages"])
        for call in state["pending"]:
            guard()
            if budget.time_left() <= 0:
                text = bounded("실행 시간 한도에 도달했습니다")
            else:
                try:
                    text = executor.execute(call)
                except TimeoutError:
                    guard()
                    if budget.time_left() > 0:
                        raise
                    text = bounded("실행 시간 한도에 도달했습니다")
            trace(dict(kind="tool", name=call.name, args=call.args, result=text))
            messages.append(ToolMessage(text, tool_call_id=call.id, name=call.name))
        return {"messages": messages, "pending": ()}

    def finalize(state: _State) -> dict[str, Any]:
        executor.notices.append("limit_reached")
        return response(state, final=True)

    def check_evidence(state: _State) -> dict[str, Any]:
        guard()
        submission = state["submission"]
        if submission is None:
            raise RuntimeError("missing_submission")
        first = state["first_verified"]
        if first is not None and submission.markdown is None:
            return {"verified": first}

        started = budget.elapsed
        draft = submission.draft
        kept = verify(
            draft,
            deps=deps,
            ledger=ledger,
            budget=budget,
            check_cancel=guard,
            cached_supported=state["verify_cache"],
        )
        guard()
        supported = set(kept)
        unsupported = tuple(unit for i, unit in enumerate(draft.units) if i not in supported)
        checked = _Verified(submission, kept, unsupported, 2 if state["verify_sent_back"] else 1)
        sent_back = (
            bool(unsupported)
            and not state["verify_sent_back"]
            and not state["final"]
            and not budget.exhausted
            and budget.time_left() >= COVERAGE_MIN_S
        )
        executor.steps.append(
            dict(
                tool="check_evidence",
                removed=len(unsupported),
                sent_back=sent_back,
                seconds=round(budget.elapsed - started, 3),
            )
        )
        if sent_back:
            return {
                "messages": [
                    *state["messages"],
                    HumanMessage(_evidence_correction(checked, sorted(ledger.numbers))),
                ],
                "submission": None,
                "verify_sent_back": True,
                "first_verified": checked,
                "verify_cache": frozenset(verification_key(draft.units[i]) for i in kept),
            }
        return {"verified": first if first is not None and len(kept) < len(first.keep) else checked}

    def compose_answer(state: _State) -> dict[str, Any]:
        guard()
        checked = state["verified"]
        if checked is None:
            raise RuntimeError("missing_verification")
        submission = checked.submission
        answer = compose(
            submission.draft,
            ledger,
            keep=checked.keep,
            not_found=submission.not_found,
            notices=tuple(dict.fromkeys(executor.notices)),
        )
        removed = [
            dict(text=u.text, reason="unsupported", cited=list(u.evidence), round=checked.round)
            for u in checked.unsupported
        ]
        removed.extend(
            dict(text=t, reason="unsourced", cited=[], round=checked.round)
            for t in submission.draft.unsourced
        )
        process = dict(
            steps=executor.steps,
            searched=ledger.searched,
            research_count=ledger.research_used,
            removed=removed,
        )
        return {
            "result": RunResult(
                answer,
                ledger,
                process,
                budget.calls,
                observed.calls,
                ledger.research_used,
                saved_summary,
                saved_seq,
            )
        }

    graph = StateGraph(_State)
    for name, node in (
        ("prepare", prepare),
        ("agent", agent),
        ("tools", tools),
        ("finalize", finalize),
        ("verify", check_evidence),
        ("compose", compose_answer),
    ):
        graph.add_node(name, node)
    graph.add_edge(START, "prepare")
    graph.add_edge("prepare", "agent")
    graph.add_conditional_edges("agent", _after_agent, ["verify", "finalize", "tools"])
    graph.add_edge("tools", "agent")
    graph.add_edge("finalize", "verify")
    graph.add_conditional_edges("verify", _after_verify, ["agent", "compose"])
    graph.add_edge("compose", END)
    return graph.compile()


def run(
    question: str,
    history: Sequence[Turn] = (),
    *,
    deps: Deps,
    budget: Budget | None = None,
    check_cancel: Callable[[], None] = lambda: None,
    progress: Callable[[str], None] = lambda _: None,
    trace: Callable[[dict[str, Any]], None] = lambda _: None,
    summary: str = "",
    summary_upto_seq: int = 0,
) -> RunResult:
    if not question.strip() or len(question) > 2000:
        raise ValueError("invalid_question")
    budget = budget or Budget()
    graph = build_graph(
        question,
        history,
        deps=deps,
        budget=budget,
        check_cancel=check_cancel,
        trace=trace,
        summary=summary,
        summary_upto_seq=summary_upto_seq,
    )
    initial: _State = dict(
        messages=[],
        pending=(),
        submission=None,
        rejected=False,
        checked=False,
        final=False,
        verify_sent_back=False,
        first_verified=None,
        verify_cache=frozenset(),
        verified=None,
        result=None,
    )
    result = None
    progress("prepare")
    nodes: list[dict[str, object]] = []
    last_elapsed = budget.elapsed
    for update in graph.stream(
        initial, {"recursion_limit": budget.max_calls * 2 + 12}, stream_mode="updates"
    ):
        check_cancel()
        for node, values in update.items():
            elapsed = budget.elapsed
            nodes.append(
                dict(stage=node, elapsed_s=round(elapsed, 3), seconds=round(elapsed - last_elapsed, 3))
            )
            last_elapsed = elapsed
            following = {
                "prepare": "agent",
                "tools": "agent",
                "finalize": "verify",
                "compose": "done",
            }.get(node, "agent")
            if node == "agent":
                following = _after_agent(values)
            elif node == "verify":
                following = _after_verify(values)
            progress(following)
            if values.get("result") is not None:
                result = values["result"]
    if not isinstance(result, RunResult):
        raise RuntimeError("missing_result")
    result.process["nodes"] = nodes
    return result
