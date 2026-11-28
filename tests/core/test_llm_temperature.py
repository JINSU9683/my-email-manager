import pytest

from mailmgr.core.config import ConfigStore
from mailmgr.core.llm.config import DataClass, Endpoint, EndpointKind, StageConfig, load_stage
from mailmgr.core.llm.gateway import default_chat_factory

SUB_STAGES = (
    "qa_semantic_search",
    "qa_explore",
    "qa_verify",
    "qa_inquiry",
    "qa_digest_rank",
    "qa_compact",
    "qa_coverage",
)


@pytest.mark.parametrize("stage", SUB_STAGES)
def test_qa_sub_and_judgement_stages_default_to_zero_temperature(tmp_path, stage):
    assert load_stage(ConfigStore(tmp_path), stage).temperature == 0


def test_main_stage_keeps_model_default_temperature(tmp_path):
    assert load_stage(ConfigStore(tmp_path), "qa_main").temperature is None


def test_openai_compatible_and_ollama_clients_receive_temperature():
    remote = Endpoint("nv", EndpointKind.OPENAI, "https://example.test/v1", frozenset(DataClass))
    local = Endpoint("ollama", EndpointKind.OPENAI, "http://127.0.0.1:11434/v1", frozenset(DataClass))
    stage = StageConfig("s", "nv", "m", temperature=0.0, thinking=False)
    assert default_chat_factory(remote, stage, "key").temperature == 0.0
    assert default_chat_factory(local, stage, None).temperature == 0.0
    assert default_chat_factory(remote, StageConfig("s", "nv", "m"), "key").temperature is None
