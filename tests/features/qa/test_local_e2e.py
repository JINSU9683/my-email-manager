from dataclasses import replace

import pytest

from mailmgr.app.assembly import open_store
from mailmgr.app.qa_llm import QaLlm
from mailmgr.core.llm import LlmGateway, MemoryCredentialStore, load_stage, save_stage
from mailmgr.features.qa.domain.limits import Budget
from mailmgr.features.qa.graph import run
from mailmgr.features.qa.ports import Deps

from .fakes import LOCAL_DISABLED, FakeRead, FakeSearch


@pytest.mark.skipif(LOCAL_DISABLED, reason="로컬 LLM 옵트인")
@pytest.mark.parametrize("mode", ["native", "json"])
def test_local_model_answers_synthetic_question_with_correct_citation(tmp_path, mode):
    store = open_store(tmp_path / "data", tmp_path / "config")
    for stage in ("qa_main", "qa_explore"):
        save_stage(store.config, replace(load_stage(store.config, stage), tool_mode=mode))
    read = FakeRead()
    llm = QaLlm(store, LlmGateway(MemoryCredentialStore(), tmp_path / "logs", config=store.config))
    try:
        result = run(
            "납품일은 언제인가요? semantic_search로 납품 일정을 찾고 답하세요.",
            deps=Deps(read, FakeSearch(read), llm),
            budget=Budget(time_limit_s=90),
        )
        assert result.answer.outcome in ("answered", "partial")
        assert result.answer.citations[0].mail_id == 1
        assert "20" in result.answer.answer_md
        assert result.research_count <= 2
    finally:
        store.close()
