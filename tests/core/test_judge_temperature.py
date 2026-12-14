"""답변 채점 단계는 같은 답에 같은 판정을 내도록 온도 0으로 부른다(2026-12-14 사용자 결정)."""

from mailmgr.core.llm.defaults import (
    JUDGE_STAGE_NAMES,
    NEMOTRON_ENDPOINT,
    default_stages,
    prefer_nemotron,
)


def test_every_judge_stage_defaults_to_temperature_zero() -> None:
    stages = default_stages()
    for name in JUDGE_STAGE_NAMES:
        assert stages[name].temperature == 0.0, name


def test_nemotron_judge_keeps_temperature_zero() -> None:
    stage = prefer_nemotron(default_stages()["qa_eval_judge"], {NEMOTRON_ENDPOINT})
    assert stage.endpoint == NEMOTRON_ENDPOINT
    assert stage.temperature == 0.0


def test_main_agent_temperature_untouched() -> None:
    assert default_stages()["qa_main"].temperature is None
