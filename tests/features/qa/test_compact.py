from langchain_core.messages import HumanMessage

from mailmgr.core.llm.gateway import LlmResult
from mailmgr.features.qa.compact import compact
from mailmgr.features.qa.domain.limits import Budget

from .fakes import FakeLlm


def test_compaction_over_threshold_saves_and_reuses_summary():
    llm = FakeLlm(LlmResult("메일 42: 납품 일정", 1, "fake", "fake"), input_chars=3000)
    turns = [
        {"seq": i, "status": "done", "question": "질문" * 100, "answer_md": "답" * 500} for i in range(1, 5)
    ]
    summary, upto = compact(turns, llm=llm, budget=Budget(), check_cancel=lambda: None, fixed_chars=300)
    assert upto == 3 and "42" in summary
    compact(
        turns,
        llm=llm,
        budget=Budget(),
        check_cancel=lambda: None,
        summary=summary,
        summary_upto_seq=upto,
        fixed_chars=300,
    )
    assert len(llm.calls) == 1
    assert all(isinstance(m, HumanMessage) for m in llm.calls[0][1])
