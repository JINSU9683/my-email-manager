"""qa LLM 포트를 게이트웨이·짧은 실행 기록 저장·질의 GPU 임대로 연결한다."""

from collections.abc import Callable, Sequence
from dataclasses import replace
from time import monotonic, sleep
from urllib.parse import urlparse

from langchain_core.messages import BaseMessage

from mailmgr.core.jobs.gpu import GpuLease
from mailmgr.core.llm import DataClass, EndpointKind, LlmGateway, LlmResult
from mailmgr.core.llm.config import load_endpoint, load_stage
from mailmgr.core.llm.runs import insert_run
from mailmgr.core.llm.tools import ToolSpec, json_instruction
from mailmgr.core.store import Store
from mailmgr.features.qa.compact import message_chars, trim_messages


class QaLlm:
    def __init__(self, store: Store, gateway: LlmGateway, lease: GpuLease | None = None) -> None:
        self.store, self.gateway, self.lease = store, gateway, lease

    def input_chars(self, stage: str) -> int:
        return self.gateway.input_chars(stage)

    def call(
        self,
        stage: str,
        messages: Sequence[BaseMessage],
        *,
        tools: Sequence[ToolSpec] | None = None,
        validate: Callable[[str], object] | None = None,
        time_left: float | None = None,
    ) -> LlmResult:
        deadline = monotonic() + time_left if time_left is not None else None
        st = load_stage(self.gateway.config, stage)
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
                if tools:
                    reserve += len(json_instruction(tools))
                available = min(limit, self.gateway.input_chars(stage)) - reserve
                fitted = trim_messages(messages, available)
                if sum(message_chars(m) for m in fitted) > available:
                    raise ValueError("qa_context_limit")
                return fitted

            detached = self.gateway.prepare(
                stage,
                messages,
                DataClass.COMPANY_MAIL,
                tools=tools,
                validate=validate,
                wait_limit=remaining,
                fit=fit,
            ).run_detached()
            # save()는 오류를 다시 던져 batch를 롤백할 수 있으므로 기록을 먼저 확정한다.
            last = 0
            with self.store.batch() as conn:
                for row in detached.rows:
                    last = insert_run(conn, row)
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
