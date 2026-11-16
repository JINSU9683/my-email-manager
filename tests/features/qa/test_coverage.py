from mailmgr.core.llm.defaults import default_stages
from mailmgr.features.qa.coverage import uncovered_parts
from mailmgr.features.qa.domain.limits import Budget

from .fakes import Coverage, FakeLlm


def check(llm, question="질문", answer="답 [1]"):
    return uncovered_parts(question, answer, [], llm=llm, budget=Budget(), check_cancel=lambda: None)


def test_only_explicit_false_counts_as_uncovered():
    parts = [
        {"part": "날짜", "covered": False},
        {"part": "파일명", "covered": True},
        {"part": "참석자"},  # 판단 없음
        {"part": "  ", "covered": False},  # 빈 이름
        {"covered": False},
        "글자",
    ]
    assert check(FakeLlm(Coverage({"parts": parts}))) == ["날짜"]


def test_oversized_input_is_not_checked():
    llm = FakeLlm(input_chars=600)
    assert check(llm, answer="가" * 200) is None and llm.calls == []


def test_missing_parts_key_is_failure():
    assert check(FakeLlm(Coverage({"items": []}))) is None


def test_stage_default_matches_other_agent_json_stages():
    stage = default_stages()["qa_coverage"]
    assert (stage.endpoint, stage.model, stage.num_ctx, stage.retries, stage.thinking) == (
        "ollama",
        "gemma4:e4b",
        32768,
        1,
        False,
    )
    assert (stage.response_format, stage.max_tokens, stage.timeout) == ("json", 512, 30)
