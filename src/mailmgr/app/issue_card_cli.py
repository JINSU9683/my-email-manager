"""조정 기간용 이슈 단위 스레드 카드 생성 명령(`mailmgr debug issue-card`)."""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from contextlib import ExitStack, closing
from pathlib import Path
from typing import Any

from mailmgr.app.assembly import gateway, open_store
from mailmgr.app.cli import _expand_qa_endpoints
from mailmgr.app.config import Settings
from mailmgr.app.search_runtime import SearchRuntime
from mailmgr.core.jobs import AlreadyRunningError, RunLock
from mailmgr.core.llm import LlmGateway, load_endpoint, load_stage
from mailmgr.core.llm.config import is_local_ollama, list_endpoints, swapped_endpoints
from mailmgr.features.interpretation.issue_agent import ISSUE_STAGE
from mailmgr.features.interpretation.issue_cards import StepResult, build_thread
from mailmgr.features.interpretation.thread_cards import thread_input
from mailmgr.features.triage.mailbox import owner_identity
from mailmgr.features.triage.service import current_state


def _repo_roots() -> tuple[Path, ...]:
    roots: list[Path] = []
    for start in (Path(__file__).resolve().parent, Path.cwd().resolve()):
        for cand in (start, *start.parents):
            if (cand / ".git").exists() or (cand / "pyproject.toml").is_file():
                if cand not in roots:
                    roots.append(cand)
                break
    return tuple(roots)


def _is_inside_repo(path: Path) -> bool:
    target = path.resolve()
    return any(target == root or target.is_relative_to(root) for root in _repo_roots())


def issue_card_command(
    settings: Settings,
    *,
    thread_id: int,
    reset: bool = False,
    max_batches: int | None = None,
    endpoints: str | None = None,
    trace_path: Path | None = None,
    gateway_override: LlmGateway | None = None,
) -> int:
    if trace_path is not None and _is_inside_repo(trace_path):
        print("추적 파일(--trace)은 저장소 밖 경로로 지정해야 합니다", file=sys.stderr)
        return 1
    if not (settings.data_dir / "mail.db").is_file():
        print("데이터베이스를 찾을 수 없습니다", file=sys.stderr)
        return 1
    if max_batches is not None and max_batches < 1:
        print("--batches는 1 이상이어야 합니다", file=sys.stderr)
        return 1
    try:
        with ExitStack() as cleanup:
            cleanup.enter_context(RunLock(settings.data_dir))
            store = open_store(settings.data_dir, settings.config_dir)
            cleanup.callback(store.close)
            llm = gateway_override if gateway_override is not None else gateway(settings)

            if endpoints is not None:
                try:
                    selected = _expand_qa_endpoints(
                        endpoints, {ep.name for ep in list_endpoints(store.config)}
                    )
                except ValueError as exc:
                    print(str(exc), file=sys.stderr)
                    return 1
                base_stage = load_stage(store.config, ISSUE_STAGE)
                cleanup.enter_context(
                    swapped_endpoints({base_stage.endpoint: selected[0]}, stages=(ISSUE_STAGE,))
                )

            with closing(store.reader()) as rconn:
                identity = owner_identity(rconn, store.config)
                owners = identity.addresses
                owner_names = identity.names
                initial_value = thread_input(rconn, thread_id, current_state, owners)
            if initial_value is None:
                print(
                    f"스레드 {thread_id}을(를) 찾을 수 없거나 등재 메일·파일 해석이 준비되지 않았습니다",
                    file=sys.stderr,
                )
                return 1

            stage = load_stage(store.config, ISSUE_STAGE)
            ep = load_endpoint(store.config, stage.endpoint)
            if gateway_override is None and is_local_ollama(ep):
                runtime = SearchRuntime(settings)
                cleanup.callback(runtime.close)
                runtime.lease.acquire("ollama", stage.model)
                cleanup.callback(runtime.lease.release, "ollama")

            on_trace: Callable[[dict[str, Any]], None] | None = None
            if trace_path is not None:
                resolved_trace = trace_path.resolve()
                resolved_trace.parent.mkdir(parents=True, exist_ok=True)
                trace_handle = cleanup.enter_context(resolved_trace.open("w", encoding="utf-8"))

                def write_trace(record: dict[str, Any]) -> None:
                    trace_handle.write(json.dumps(record, ensure_ascii=False) + "\n")
                    trace_handle.flush()

                on_trace = write_trace

            batch_no = 0

            def on_step(res: StepResult) -> None:
                nonlocal batch_no
                batch_no += 1
                total_corr = res.line_corrections + res.mail_corrections
                corr_part = (
                    f" · 보정 {total_corr}(줄 {res.line_corrections}·메일 {res.mail_corrections})"
                    if total_corr
                    else " · 보정 0"
                )
                ignore_details: list[str] = []
                if res.duplicate_ignored:
                    ignore_details.append(f"중복 {res.duplicate_ignored}")
                if res.fact_cap_ignored:
                    ignore_details.append(f"사실 상한 {res.fact_cap_ignored}")
                ignore_part = (
                    f" · 무시 {res.ignored}({', '.join(ignore_details)})"
                    if ignore_details
                    else f" · 무시 {res.ignored}"
                )
                auto_part = f" · 자동 완료 {res.auto_completed}" if res.auto_completed else ""
                dir_part = f" · 방향 보정 {res.direction_overrides}" if res.direction_overrides else ""
                close_order_part = f" · 닫기 순서 보정 {res.close_reordered}" if res.close_reordered else ""
                events_part = (
                    f" · 사건 {res.events_total}(미반영 {res.unreflected_events})" if res.events_total else ""
                )
                bad_ev_part = f" · 사건 인용 제외 {res.bad_event_quotes}" if res.bad_event_quotes else ""
                closed_part = (
                    f" · 닫힌 이슈 열린 항목 {res.closed_open_items}개" if res.closed_open_items else ""
                )
                empty_part = " · 빈 첫 카드" if res.empty_first_card else ""
                suffix = f" ({res.status})" if res.status != "saved" else ""
                if res.drop_reasons:
                    suffix += f" [버림 이유: {', '.join(res.drop_reasons)}]"
                print(
                    f"묶음 {batch_no}: {res.total}통 중 {res.reflected}통 반영"
                    f" · 조회 {res.lookups} · 변경 {res.changes} · 버림 {res.dropped}"
                    f"{ignore_part}{auto_part}{dir_part}{close_order_part}{corr_part}{events_part}"
                    f"{bad_ev_part}{closed_part}{empty_part}{suffix}"
                )

            results = build_thread(
                store,
                llm,
                thread_id,
                current_state,
                owners,
                owner_names=owner_names,
                reset=reset,
                max_batches=max_batches,
                on_step=on_step,
                on_trace=on_trace,
            )
            if not results:
                print(f"스레드 {thread_id}: 이미 모든 등재 메일이 반영되었습니다")
                return 0
            last = results[-1]
            if last.status in ("failed", "stale"):
                print(f"스레드 {thread_id}: 묶음 처리가 끝나지 않았습니다({last.status})", file=sys.stderr)
                return 1
            return 0
    except AlreadyRunningError:
        print("서버 또는 다른 작업이 실행 중이어서 이슈 카드를 만들지 않았습니다", file=sys.stderr)
    except (OSError, ValueError, RuntimeError):
        print("이슈 카드 생성 작업을 끝내지 못했습니다. 설정과 실행 기록을 확인하세요", file=sys.stderr)
    return 1
