"""실제 Ollama 표준 도구는 콜백을 주어도 한 번의 최종 초안으로 남는다."""

import os
from dataclasses import replace

import pytest
from langchain_core.messages import HumanMessage

from mailmgr.core.config import default_config_store
from mailmgr.core.llm import DataClass, LlmGateway, MemoryCredentialStore, load_stage, save_stage
from mailmgr.core.llm.config import EndpointKind, load_endpoint
from mailmgr.core.llm.gateway import default_chat_factory
from mailmgr.features.qa.tools import SUBMIT


@pytest.mark.skipif(os.environ.get("MAILMGR_TEST_LLM") != "1", reason="local LLM opt-in")
def test_local_ollama_native_submission_has_no_deltas(tmp_path):
    config = default_config_store()
    stage = replace(
        load_stage(config, "qa_main"),
        system_prompt='Call submit_answer with answer="synthetic" and not_found=[].',
        retries=0,
    )
    save_stage(config, stage)
    endpoint = load_endpoint(config, stage.endpoint)
    assert endpoint.kind == EndpointKind.OPENAI and endpoint.base_url.startswith("http://127.0.0.1:11434")

    def factory(ep, st, key):
        return default_chat_factory(ep, st, key).model_copy(update={"temperature": 0})

    gateway = LlmGateway(MemoryCredentialStore(), tmp_path / "logs", factory, config=config)
    deltas = []
    detached = gateway.prepare(
        "qa_main",
        [
            HumanMessage(
                "Use the submit_answer tool with exactly these arguments: "
                '{"answer":"synthetic","not_found":[]}. Do not reply with text.'
            )
        ],
        DataClass.COMPANY_MAIL,
        tools=[SUBMIT],
        on_delta=deltas.append,
    ).run_detached()
    assert detached.error is None
    assert detached.result.status == "done"
    assert detached.result.tool_calls, repr(detached.result)
    assert detached.result.tool_calls[0].name == "submit_answer"
    assert detached.result.tool_calls[0].args["answer"] == "synthetic"
    assert deltas == []
    assert detached.rows[0][7] > 0 and detached.rows[0][8] > 0
