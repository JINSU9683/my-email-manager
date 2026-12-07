"""이슈 단위 스레드 카드 묶음 처리: prepare_step(읽기) → run_step(모델) → apply_step(쓰기)."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Collection, Mapping
from contextlib import closing
from dataclasses import dataclass
from typing import Any

from mailmgr.core.llm import LlmGateway
from mailmgr.core.llm.runs import record_run_counts
from mailmgr.core.store import Store
from mailmgr.features.interpretation.domain.issue_card import (
    ACTIVE_ISSUE_STATUSES,
    ISSUE_FORMAT,
    IssueCard,
    Simulation,
)
from mailmgr.features.interpretation.domain.issue_input import (
    NEW_SHARE_RATIO,
    SHORT_MAX_MAILS,
    SHORT_RATIO,
    UpdatePlan,
    is_short,
    plan_update,
    render_card,
    render_new,
    split_batch,
)
from mailmgr.features.interpretation.domain.thread_card import Member
from mailmgr.features.interpretation.issue_agent import (
    StepInput,
    StepOutput,
    data_budget,
    run_agent,
    run_once,
)
from mailmgr.features.interpretation.issue_store import (
    StoredCard,
    clear_card,
    load_card,
    progress,
    reflected,
    reflected_lines,
    save_card,
    save_failure,
)
from mailmgr.features.interpretation.service import MailState
from mailmgr.features.interpretation.thread_cards import ThreadInput, body_hash, thread_input


@dataclass(frozen=True)
class Step:
    value: ThreadInput
    stored: StoredCard | None
    rebuild: bool
    batch: tuple[Member, ...]
    cut: bool
    input: StepInput
    card_hash: str | None


@dataclass(frozen=True)
class StepResult:
    status: str  # 'saved' | 'failed' | 'stale' | 'done'
    reflected: int
    total: int
    lookups: int
    changes: int
    dropped: int
    drop_reasons: tuple[str, ...] = ()
    line_corrections: int = 0
    mail_corrections: int = 0
    ignored: int = 0
    duplicate_ignored: int = 0
    fact_cap_ignored: int = 0
    direction_overrides: int = 0
    auto_completed: int = 0
    close_reordered: int = 0
    closed_open_items: int = 0
    first_closed_open_items: int = 0
    empty_first_card: bool = False
    first_empty_first_card: bool = False
    events_total: int = 0
    bad_event_quotes: int = 0
    fact_capped_events: int = 0
    unreflected_events: int = 0
    first_unreflected_events: int = 0


def prepare_step(
    conn: sqlite3.Connection,
    thread_id: int,
    state: MailState,
    owners: Collection[str],
    gateway: LlmGateway,
    *,
    reset: bool = False,
    owner_names: Collection[str] = (),
) -> Step | None:
    """다음 묶음 한 번의 입력을 준비한다. 할 일이 없으면 None."""
    value = thread_input(conn, thread_id, state, owners)
    if value is None:
        return None
    card_row = conn.execute("SELECT input_hash FROM thread_card WHERE thread_id=?", (thread_id,)).fetchone()
    card_hash = str(card_row["input_hash"]) if card_row is not None else None
    stored = load_card(conn, thread_id, value.members)
    ref = reflected(conn, thread_id)

    if reset or stored is None or stored.format < ISSUE_FORMAT:
        plan = UpdatePlan(True, value.members)
    else:
        plan = plan_update(value.members, ref, method=stored.method, input_hash=stored.input_hash)
    if not plan.rebuild and not plan.new:
        return None

    if plan.rebuild:
        base_card = IssueCard("", (), frozenset())
        base_lines: tuple[tuple[int, str, str], ...] = ()
    else:
        assert stored is not None  # noqa: S101 - 위 분기에서 plan.rebuild=False면 stored가 있다
        base_card = stored.card
        base_lines = reflected_lines(conn, thread_id, value.members)

    no_tools_budget = data_budget(gateway, tools=False)
    tools_budget = data_budget(gateway, tools=True)

    if plan.rebuild:
        if is_short(value.members, no_tools_budget):
            batch = value.members
            cut = False
            use_tools = False
            budget = no_tools_budget
        else:
            share = int(no_tools_budget * NEW_SHARE_RATIO)
            count, cut = split_batch(plan.new, share)
            batch = plan.new[:count]
            use_tools = False
            budget = no_tools_budget
    else:
        has_closed = any(issue.status not in ACTIVE_ISSUE_STATUSES for issue in base_card.issues)
        can_no_tools = False
        if len(plan.new) <= SHORT_MAX_MAILS and not has_closed:
            half_budget = int(no_tools_budget * SHORT_RATIO)
            _, single_cut = split_batch(plan.new, half_budget)
            if not single_cut:
                card_text = render_card(base_card, base_lines, (), no_tools_budget)
                new_text = render_new(plan.new, no_tools_budget)
                if len(card_text) + len(new_text) <= half_budget:
                    can_no_tools = True
        if can_no_tools:
            batch = plan.new
            cut = False
            use_tools = False
            budget = no_tools_budget
        else:
            share = int(tools_budget * NEW_SHARE_RATIO)
            count, cut = split_batch(plan.new, share)
            batch = plan.new[:count]
            use_tools = True
            budget = tools_budget

    upto_n = batch[-1].n
    visible = tuple(m for m in value.members if m.n <= upto_n)
    step_input = StepInput(
        thread_id=thread_id,
        title=value.title,
        people=value.people,
        card=base_card,
        lines=base_lines,
        visible=visible,
        new=batch,
        use_tools=use_tools,
        data_budget=budget,
        owners=tuple(owners),
        owner_names=tuple(owner_names),
    )
    return Step(value, stored, plan.rebuild, batch, cut, step_input, card_hash)


def run_step(gateway: LlmGateway, step: Step) -> StepOutput:
    """DB 없이 모델(도구 없는 한 번 또는 LangGraph 에이전트)을 실행한다."""
    if step.input.use_tools:
        return run_agent(gateway, step.input)
    return run_once(gateway, step.input)


def _is_stale(conn: sqlite3.Connection, step: Step, state: MailState) -> bool:
    cur_row = conn.execute(
        "SELECT input_hash FROM thread_card WHERE thread_id=?", (step.value.thread_id,)
    ).fetchone()
    cur_hash = str(cur_row["input_hash"]) if cur_row is not None else None
    if cur_hash != step.card_hash:
        return True
    fresh = thread_input(conn, step.value.thread_id, state, ())
    if fresh is None:
        return True
    upto_n = step.batch[-1].n
    expected_prefix = [
        (m.mail_id, body_hash(m.source), m.file_hash) for m in step.value.members if m.n <= upto_n
    ]
    fresh_prefix = [
        (m.mail_id, body_hash(m.source), m.file_hash) for m in fresh.members[: len(expected_prefix)]
    ]
    return fresh_prefix != expected_prefix


def apply_step(
    conn: sqlite3.Connection,
    step: Step,
    output: StepOutput,
    state: MailState,
) -> StepResult:
    """쓰기 트랜잭션 안에서 실행 기록을 남기고 반영 직전 확인 뒤 카드를 저장한다."""
    last_run_id: int | None = None
    last_model: str | None = None
    for detached in output.runs:
        saved_run = detached.save(conn)
        last_run_id = saved_run.ai_run_id
        last_model = saved_run.model

    if _is_stale(conn, step, state):
        ref_count, total = progress(conn, step.value.thread_id, step.value)
        return StepResult("stale", ref_count, total, output.lookups, 0, 0)

    if output.payload is None or output.simulation is None:
        save_failure(conn, step.value, model=last_model, run_id=last_run_id)
        ref_count, total = progress(conn, step.value.thread_id, step.value)
        return StepResult("failed", ref_count, total, output.lookups, 0, 0)

    if step.rebuild:
        clear_card(conn, step.value.thread_id)
    upto_n = step.batch[-1].n
    dropped = len(output.simulation.errors)
    applied = output.simulation.applied
    ignored = output.simulation.ignored
    dup_ignored = output.simulation.duplicate_ignored
    fact_cap_ignored = output.simulation.fact_cap_ignored
    dir_overrides = output.simulation.direction_overrides
    auto_completed = output.simulation.auto_completed
    close_reordered = output.simulation.close_reordered
    closed_open_cnt = sum(len(entry.items) for entry in output.closed_open_items)
    first_closed_open_cnt = sum(len(entry.items) for entry in output.first_closed_open_items)
    line_corr = sum(1 for c in output.simulation.corrections if c.kind == "line")
    mail_corr = sum(1 for c in output.simulation.corrections if c.kind == "mail")
    save_card(
        conn,
        step.value,
        output.simulation.card,
        output.payload.mails,
        upto_n,
        model=last_model,
        run_id=last_run_id,
        truncated=step.cut,
        dropped=dropped,
    )
    if last_run_id is not None:
        record_run_counts(
            conn,
            last_run_id,
            thread_id=step.value.thread_id,
            batch_first=step.batch[0].n,
            batch_last=upto_n,
            new_mails=len(step.batch),
            lookups=output.lookups,
            changes=applied,
            dropped=dropped,
            ignored=ignored,
            duplicate_ignored=dup_ignored,
            fact_cap_ignored=fact_cap_ignored,
            direction_overrides=dir_overrides,
            auto_completed=auto_completed,
            close_reordered=close_reordered,
            line_corrections=line_corr,
            mail_corrections=mail_corr,
            events_total=output.events_total,
            bad_event_quotes=output.bad_event_quotes,
            fact_capped_events=output.fact_capped_events,
            unreflected_events=len(output.unreflected_events),
            closed_open_items=closed_open_cnt,
            empty_first_card=int(output.empty_first_card),
        )
    ref_count, total = progress(conn, step.value.thread_id, step.value)
    reasons = tuple(err.reason for err in output.simulation.errors)
    return StepResult(
        "saved",
        ref_count,
        total,
        output.lookups,
        applied,
        dropped,
        reasons,
        line_corrections=line_corr,
        mail_corrections=mail_corr,
        ignored=ignored,
        duplicate_ignored=dup_ignored,
        fact_cap_ignored=fact_cap_ignored,
        direction_overrides=dir_overrides,
        auto_completed=auto_completed,
        close_reordered=close_reordered,
        closed_open_items=closed_open_cnt,
        first_closed_open_items=first_closed_open_cnt,
        empty_first_card=output.empty_first_card,
        first_empty_first_card=output.first_empty_first_card,
        events_total=output.events_total,
        bad_event_quotes=output.bad_event_quotes,
        fact_capped_events=output.fact_capped_events,
        unreflected_events=len(output.unreflected_events),
        first_unreflected_events=len(output.first_unreflected_events),
    )


def _sim_trace(sim: Simulation, changes: tuple[Mapping[str, Any], ...]) -> dict[str, Any]:
    dropped_rows: list[dict[str, Any]] = []
    for err in sim.errors:
        change = changes[err.index] if 0 <= err.index < len(changes) else None
        op = (
            "add_issue.item"
            if err.item_index is not None
            else (change.get("op") if isinstance(change, Mapping) else None)
        )
        dropped_rows.append(
            {
                "index": err.index,
                "item_index": err.item_index,
                "location": err.location,
                "op": op,
                "reason": err.reason,
                "mail": err.mail,
                "quote": err.quote,
                "cause_index": err.cause_index,
                "cause_item_index": err.cause_item_index,
            }
        )
    return {
        "applied": sim.applied,
        "ignored": sim.ignored,
        "duplicate_ignored": sim.duplicate_ignored,
        "fact_cap_ignored": sim.fact_cap_ignored,
        "direction_overrides": sim.direction_overrides,
        "auto_completed": sim.auto_completed,
        "close_reordered": sim.close_reordered,
        "dropped": dropped_rows,
    }


def _corr_trace(sim: Simulation | None) -> dict[str, Any]:
    if sim is None:
        return {"line": 0, "mail": 0, "items": []}
    return {
        "line": sum(1 for c in sim.corrections if c.kind == "line"),
        "mail": sum(1 for c in sim.corrections if c.kind == "mail"),
        "items": [{"index": c.index, "kind": c.kind} for c in sim.corrections],
    }


def build_trace_record(
    batch_no: int,
    step: Step,
    output: StepOutput,
    result: StepResult,
) -> dict[str, Any]:
    """조정용 JSONL 추적 파일에 남길 묶음 한 줄을 만든다(원문 출력·도구 호출·시험 적용·보정)."""
    calls: list[dict[str, Any]] = []
    for idx, detached in enumerate(output.runs):
        res = detached.result
        in_tok = sum(int(r[7]) for r in detached.rows if len(r) > 8 and isinstance(r[7], int))
        out_tok = sum(int(r[8]) for r in detached.rows if len(r) > 8 and isinstance(r[8], int))
        text_val = res.text if res is not None else ""
        calls.append(
            {
                "index": idx,
                "status": res.status if res is not None else "error",
                "model": res.model if res is not None else None,
                "endpoint": res.endpoint if res is not None else None,
                "attempts": res.attempts if res is not None else len(detached.rows),
                "input_tokens": in_tok,
                "output_tokens": out_tok,
                "text_len": len(text_val),
                "text": text_val,
                "tool_calls": [
                    {"name": tc.name, "args": dict(tc.args)}
                    for tc in (res.tool_calls if res is not None else ())
                ],
                "error": type(detached.error).__name__ if detached.error is not None else None,
            }
        )
    final_changes = output.payload.changes if output.payload is not None else ()
    record: dict[str, Any] = {
        "batch": batch_no,
        "thread_id": step.value.thread_id,
        "first_n": step.batch[0].n,
        "last_n": step.batch[-1].n,
        "use_tools": step.input.use_tools,
        "status": result.status,
        "lookups": output.lookups,
        "returned": output.returned,
        "calls": calls,
        "simulation": (
            _sim_trace(output.simulation, final_changes) if output.simulation is not None else None
        ),
        "corrections": _corr_trace(output.simulation),
        "events": {
            "total": output.events_total,
            "by_type": dict(output.event_type_counts),
            "bad_quotes": output.bad_event_quotes,
            "fact_capped": output.fact_capped_events,
            "unreflected": [
                {"id": u.event.id, "type": u.event.type, "reason": u.reason}
                for u in output.unreflected_events
            ],
            "unreflected_count": len(output.unreflected_events),
        },
        "auto_completed": output.simulation.auto_completed if output.simulation is not None else 0,
        "direction_overrides": output.simulation.direction_overrides if output.simulation is not None else 0,
        "fact_cap_ignored": output.simulation.fact_cap_ignored if output.simulation is not None else 0,
        "close_reordered": output.simulation.close_reordered if output.simulation is not None else 0,
        "closed_open_items": [
            {"issue": f"I{entry.issue_no}", "status": entry.status, "items": list(entry.items)}
            for entry in output.closed_open_items
        ],
        "closed_open_count": sum(len(entry.items) for entry in output.closed_open_items),
        "empty_first_card": output.empty_first_card,
    }
    if output.returned and output.first_simulation is not None:
        record["first_simulation"] = {
            **_sim_trace(output.first_simulation, output.first_changes),
            "corrections": _corr_trace(output.first_simulation),
            "unreflected": [
                {"id": u.event.id, "type": u.event.type, "reason": u.reason}
                for u in output.first_unreflected_events
            ],
            "unreflected_count": len(output.first_unreflected_events),
            "closed_open_items": [
                {"issue": f"I{entry.issue_no}", "status": entry.status, "items": list(entry.items)}
                for entry in output.first_closed_open_items
            ],
            "closed_open_count": sum(len(entry.items) for entry in output.first_closed_open_items),
            "empty_first_card": output.first_empty_first_card,
        }
    return record


def build_thread(
    store: Store,
    gateway: LlmGateway,
    thread_id: int,
    state: MailState,
    owners: Collection[str],
    *,
    owner_names: Collection[str] = (),
    reset: bool = False,
    max_batches: int | None = None,
    on_step: Callable[[StepResult], None] | None = None,
    on_trace: Callable[[dict[str, Any]], None] | None = None,
) -> list[StepResult]:
    """한 스레드의 묶음을 차례로 처리한다. 묶음마다 읽기 → 모델(트랜잭션 밖) → 쓰기를 반복한다."""
    results: list[StepResult] = []
    while max_batches is None or len(results) < max_batches:
        with closing(store.reader()) as rconn:
            step = prepare_step(
                rconn,
                thread_id,
                state,
                owners,
                gateway,
                reset=reset and not results,
                owner_names=owner_names,
            )
        if step is None:
            break
        output = run_step(gateway, step)
        with store.batch() as wconn:
            res = apply_step(wconn, step, output, state)
        results.append(res)
        if on_trace is not None:
            on_trace(build_trace_record(len(results), step, output, res))
        if on_step is not None:
            on_step(res)
        if res.status in ("failed", "stale", "done"):
            break
    return results
