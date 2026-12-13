"""qa LLM 포트를 게이트웨이·짧은 실행 기록 저장·질의 GPU 임대로 연결한다."""

import json
from collections.abc import Callable, Sequence
from dataclasses import replace
from threading import Lock
from time import monotonic, sleep

from langchain_core.messages import BaseMessage, SystemMessage

from mailmgr.core.jobs.gpu import GpuLease
from mailmgr.core.llm import LlmGateway, LlmResult
from mailmgr.core.llm.config import CLI_KINDS, is_qa_gpu_endpoint
from mailmgr.core.llm.gateway import TOKENS_PER_CHAR, BudgetExhausted, input_chars, input_limit
from mailmgr.core.llm.prompts import remember_prompt
from mailmgr.core.llm.runs import RunRow, insert_run
from mailmgr.core.llm.tools import ToolSpec, json_instruction
from mailmgr.core.store import Store
from mailmgr.features.qa.compact import message_chars, trim_messages
from mailmgr.features.qa.ports import (
    DEFAULT_RATIO,
    AttemptUsage,
    ContextConfig,
    TokenUsage,
    graph_main_request,
    usage_sink,
)
from mailmgr.features.qa.runner import question_cancelled
from mailmgr.features.qa.settings import AGENT_STAGES, qa_route

_ESTIMATED_STAGES = {"qa_semantic_search", "qa_explore"}
# 받지 못한 도구 호출의 이유를 모델에 돌려주는 단계(설계 규칙 14).
_REJECT_CALL_STAGES = {"qa_main", "qa_explore"}


class QaLlm:
    def __init__(
        self,
        store: Store,
        gateway: LlmGateway,
        lease: GpuLease | None = None,
        *,
        on_usage: Callable[[TokenUsage], None] | None = None,
    ) -> None:
        self.store, self.gateway, self.lease = store, gateway, lease
        self._usage_lock = Lock()
        self._usage = TokenUsage()
        self._ratios: dict[tuple[str, str, str], float] = {}
        self._on_usage = on_usage

    def usage(self) -> TokenUsage:
        with self._usage_lock:
            return self._usage

    def secret_values(self) -> list[str]:
        """질문 단계 연결의 자격 값. 상세 기록이 같은 글자를 가리는 데만 쓴다(기록에 남기지 않는다)."""
        values: list[str] = []
        for stage in AGENT_STAGES:
            try:
                _, endpoint = qa_route(self.gateway.config, stage)
                secret = (
                    self.gateway.credentials.get(endpoint.credential_name)
                    if endpoint.credential_name
                    else None
                )
            except Exception:  # noqa: S112 - 가리기는 기록 보조이며 실패해도 질문은 이어 간다
                continue
            if secret and secret not in values:
                values.append(secret)
        return values

    def _count(self, rows: Sequence[RunRow]) -> None:
        # insert_run 열 순서: input_tokens(7), output_tokens(8), cached_input_tokens(12). 값이 없으면 0.
        sink = usage_sink.get()
        total = TokenUsage()
        for row in rows:
            tokens = TokenUsage(int(row[7] or 0), int(row[12] or 0), int(row[8] or 0))
            if sink is not None:
                params = json.loads(row[4])
                detail = dict(
                    n=row[11],
                    endpoint=row[1],
                    model=row[2],
                    status=row[9],
                    error=row[10],
                    started_at=row[5],
                    ended_at=row[6],
                    input_tokens=tokens.input,
                    output_tokens=tokens.output,
                    cached_input=tokens.cached_input,
                    waited_s=params.get("waited_seconds"),
                    http_429_count=params.get("http_429_count"),
                    max_tokens=params.get("max_tokens"),
                )
                sink.append(AttemptUsage(tokens, int(params.get("num_ctx") or 0), detail))
            total += tokens
        self.add_usage(total)

    def add_usage(self, added: TokenUsage) -> None:
        with self._usage_lock:
            self._usage = self._usage + added
        if self._on_usage is not None:
            self._on_usage(added)

    def input_chars(self, stage: str, *, body_only: bool = False, ratio: float | None = None) -> int:
        st, _ = qa_route(self.gateway.config, stage)
        with self._usage_lock:
            ratio = self._ratios.get((stage, st.endpoint, st.model), ratio or TOKENS_PER_CHAR)
        total = input_chars(st, ratio=ratio)
        if not body_only:
            return total
        return min(total - len(st.system_prompt or ""), input_limit(st, ratio=ratio))

    def context_config(self) -> ContextConfig:
        st, ep = qa_route(self.gateway.config, "qa_main")
        identity = json.dumps([ep.name, ep.kind.value, st.model, st.tool_mode], ensure_ascii=False)
        return ContextConfig(identity, st.num_ctx, st.max_tokens)

    def main_request_overhead(self, tools: Sequence[ToolSpec], *, has_addendum: bool) -> tuple[int, int]:
        st, endpoint = qa_route(self.gateway.config, "qa_main")
        chars = len(st.system_prompt or "")
        if has_addendum and st.system_prompt:
            chars += 2
        if tools:
            cli = endpoint.kind in CLI_KINDS
            if cli or st.tool_mode == "json":
                chars += len(json_instruction(tools, cli=cli)) + (2 if chars or has_addendum else 0)
            else:
                chars += len(json.dumps([tool.native() for tool in tools], ensure_ascii=False))
        return chars, st.max_tokens

    def main_message_format(self) -> tuple[str, str]:
        st, endpoint = qa_route(self.gateway.config, "qa_main")
        kind = endpoint.kind
        return kind.value, "json" if kind in CLI_KINDS else st.tool_mode

    def call(
        self,
        stage: str,
        messages: Sequence[BaseMessage],
        *,
        tools: Sequence[ToolSpec] | None = None,
        validate: Callable[[str], object] | None = None,
        time_left: float | None = None,
        on_delta: Callable[[str], None] | None = None,
        on_body_delta: Callable[[str], None] | None = None,
        on_thinking: Callable[[str], None] | None = None,
        max_tokens: int | None = None,
    ) -> LlmResult:
        deadline = monotonic() + time_left if time_left is not None else None
        st, ep = qa_route(self.gateway.config, stage)
        # 대화 요약 호출(Claude Code 방식 압축): 메인 단계 그대로에 이 호출의 출력 상한만 바꾼다.
        # 보낼 사본을 줄이지 않고(fit 없음, 넘치면 ContextOverflow), 도구 정의는 보내되 응답은 글로 받는다.
        summarizing = stage == "qa_main" and max_tokens is not None
        if max_tokens is not None:
            st = replace(st, max_tokens=max_tokens)
        addendum = ""
        if stage == "qa_main" and messages and isinstance(messages[0], SystemMessage):
            addendum = messages[0].text
            messages = messages[1:]
        owned_main = stage == "qa_main" and (graph_main_request.get() or summarizing)
        key = (stage, st.endpoint, st.model)
        with self._usage_lock:
            ratio = self._ratios.get(key, DEFAULT_RATIO if stage in _ESTIMATED_STAGES else TOKENS_PER_CHAR)
        sent_chars = 0
        local = is_qa_gpu_endpoint(ep)

        def invoke() -> LlmResult:
            remaining = max(0.0, deadline - monotonic()) if deadline is not None else None
            if remaining is not None and remaining <= 0:
                raise TimeoutError("timeout")

            def fit(limit: int) -> Sequence[BaseMessage]:
                nonlocal sent_chars
                reserve = len(st.system_prompt or "") + (len(addendum) + 2 if addendum else 0)
                if tools:
                    reserve += len(json_instruction(tools, cli=ep.kind in CLI_KINDS))
                available = min(limit, input_chars(st, ratio=ratio) - reserve)
                fitted = trim_messages(messages, available)
                sent_chars = sum(message_chars(m) for m in fitted) + reserve
                if sent_chars - reserve > available:
                    raise ValueError("qa_context_limit")
                return fitted

            prepared = self.gateway.prepare(
                stage,
                messages,
                tools=tools,
                validate=validate,
                wait_limit=remaining,
                fit=None if owned_main else fit,
                input_ratio=ratio,
                report_overflow=owned_main,
                allow_extra_output=stage != "qa_compact",
                route=(st, ep),
                cancelled=question_cancelled.get(),
                # 서버 429는 기다려 다시 보내고 그 시간은 질문 실행 시간에서 뺀다.
                server_wait=True,
                on_delta=on_delta,
                on_body_delta=on_body_delta,
                on_thinking=on_thinking,
                free_text=summarizing,
                # 형식이 깨진 도구 호출은 같은 요청을 다시 보내지 않고 이유를 모델에 돌려준다(규칙 14).
                reject_calls=bool(tools) and not summarizing and stage in _REJECT_CALL_STAGES,
            )
            if addendum:
                # JSON 도구 모드와 기본 호출 모두 게이트웨이에서 시스템 메시지 하나를 조립한다.
                prompt = "\n\n".join(filter(None, (prepared.st.system_prompt, addendum)))
                prepared.st = replace(prepared.st, system_prompt=prompt)
                remember_prompt(self.gateway.config, prepared.st)
            detached = prepared.run_detached()
            # save()는 오류를 다시 던져 batch를 롤백할 수 있으므로 기록을 먼저 확정한다.
            last = 0
            with self.store.batch() as conn:
                for row in detached.rows:
                    last = insert_run(conn, row)
            # 실패한 시도·재시도도 비용이므로 오류를 다시 던지기 전에 센다.
            self._count(detached.rows)
            if stage in _ESTIMATED_STAGES and sent_chars:
                tokens = next((int(row[7]) for row in reversed(detached.rows) if row[7]), 0)
                if tokens:
                    with self._usage_lock:
                        self._ratios[key] = tokens / sent_chars
            if isinstance(detached.error, BudgetExhausted):
                # 질문 시간으로 줄인 호출이 끝남: 그래프가 TimeoutError로 받아 지금까지의 근거로 마무리한다.
                raise TimeoutError("timeout") from detached.error
            if detached.error is not None:
                raise detached.error
            if detached.result is None:
                raise RuntimeError("missing_llm_result")
            return replace(detached.result, ai_run_id=last)

        if local and self.lease is not None:
            gpu_deadline = min(deadline or float("inf"), monotonic() + 5)
            while True:
                with self.lease.query_use(st.model, reclaim=True) as available:
                    if available:
                        return invoke()
                if monotonic() >= gpu_deadline:
                    raise TimeoutError("gpu_wait_timeout")
                sleep(min(0.05, max(0.0, gpu_deadline - monotonic())))
        return invoke()
