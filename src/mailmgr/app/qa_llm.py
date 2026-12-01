"""qa LLM 포트를 게이트웨이·짧은 실행 기록 저장·질의 GPU 임대로 연결한다."""

import json
from collections.abc import Callable, Sequence
from dataclasses import replace
from threading import Lock
from time import monotonic, sleep
from urllib.parse import urlparse

from langchain_core.messages import BaseMessage, SystemMessage

from mailmgr.core.jobs.gpu import GpuLease
from mailmgr.core.llm import DataClass, EndpointKind, LlmGateway, LlmResult
from mailmgr.core.llm.config import CLI_KINDS, load_endpoint, load_stage
from mailmgr.core.llm.gateway import BudgetExhausted, input_limit
from mailmgr.core.llm.prompts import remember_prompt
from mailmgr.core.llm.runs import RunRow, insert_run
from mailmgr.core.llm.tools import ToolSpec, json_instruction
from mailmgr.core.store import Store
from mailmgr.features.qa.compact import message_chars, trim_messages
from mailmgr.features.qa.ports import AttemptUsage, TokenUsage, usage_sink
from mailmgr.features.qa.runner import question_cancelled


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
        self._on_usage = on_usage

    def usage(self) -> TokenUsage:
        with self._usage_lock:
            return self._usage

    def _count(self, rows: Sequence[RunRow]) -> None:
        # insert_run 열 순서: input_tokens(7), output_tokens(8), cached_input_tokens(12). 값이 없으면 0.
        sink = usage_sink.get()
        total = TokenUsage()
        for row in rows:
            tokens = TokenUsage(int(row[7] or 0), int(row[12] or 0), int(row[8] or 0))
            if sink is not None:
                params = json.loads(row[4])
                sink.append(AttemptUsage(tokens, int(params.get("num_ctx") or 0)))
            total += tokens
        self.add_usage(total)

    def add_usage(self, added: TokenUsage) -> None:
        with self._usage_lock:
            self._usage = self._usage + added
        if self._on_usage is not None:
            self._on_usage(added)

    def input_chars(self, stage: str, *, body_only: bool = False) -> int:
        total = self.gateway.input_chars(stage)
        if not body_only:
            return total
        st = load_stage(self.gateway.config, stage)
        ep = load_endpoint(self.gateway.config, st.endpoint)
        return min(total, input_limit(ep, st)) - len(st.system_prompt or "")

    def main_request_overhead(self, tools: Sequence[ToolSpec], *, has_addendum: bool) -> tuple[int, int]:
        st = load_stage(self.gateway.config, "qa_main")
        chars = len(st.system_prompt or "")
        if has_addendum and st.system_prompt:
            chars += 2
        if tools:
            cli = load_endpoint(self.gateway.config, st.endpoint).kind in CLI_KINDS
            if cli or st.tool_mode == "json":
                chars += len(json_instruction(tools, cli=cli)) + (2 if chars or has_addendum else 0)
            else:
                chars += len(json.dumps([tool.native() for tool in tools], ensure_ascii=False))
        return chars, st.max_tokens

    def main_message_format(self) -> tuple[str, str]:
        st = load_stage(self.gateway.config, "qa_main")
        kind = load_endpoint(self.gateway.config, st.endpoint).kind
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
        on_thinking: Callable[[str], None] | None = None,
    ) -> LlmResult:
        deadline = monotonic() + time_left if time_left is not None else None
        st = load_stage(self.gateway.config, stage)
        addendum = ""
        if stage == "qa_main" and messages and isinstance(messages[0], SystemMessage):
            addendum = messages[0].text
            messages = messages[1:]
        ep = load_endpoint(self.gateway.config, st.endpoint)
        parsed = urlparse(ep.base_url)
        local = (
            ep.kind == EndpointKind.OPENAI
            and parsed.hostname in {"127.0.0.1", "localhost", "::1"}
            and parsed.port == 11434
        )

        def invoke() -> LlmResult:
            remaining = max(0.0, deadline - monotonic()) if deadline is not None else None
            if remaining is not None and remaining <= 0:
                raise TimeoutError("timeout")

            def fit(limit: int) -> Sequence[BaseMessage]:
                reserve = len(st.system_prompt or "")
                if addendum:
                    reserve += len(addendum) + 2
                if tools:
                    reserve += len(json_instruction(tools, cli=ep.kind in CLI_KINDS))
                available = min(limit, self.gateway.input_chars(stage)) - reserve
                fitted = trim_messages(messages, available)
                if sum(message_chars(m) for m in fitted) > available:
                    raise ValueError("qa_context_limit")
                return fitted

            prepared = self.gateway.prepare(
                stage,
                messages,
                DataClass.COMPANY_MAIL,
                tools=tools,
                validate=validate,
                wait_limit=remaining,
                fit=fit,
                cancelled=question_cancelled.get(),
                # 서버 429는 기다려 다시 보내고 그 시간은 질문 실행 시간에서 뺀다.
                server_wait=True,
                on_delta=on_delta,
                on_thinking=on_thinking,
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
