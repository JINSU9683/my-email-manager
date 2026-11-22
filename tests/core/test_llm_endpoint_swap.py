from mailmgr.core.config import ConfigStore
from mailmgr.core.llm.config import load_stage, swapped_endpoints


def test_swap_changes_only_listed_endpoint_inside_block(tmp_path):
    config = ConfigStore(tmp_path)
    before = load_stage(config, "qa_main")
    with swapped_endpoints({before.endpoint: "second"}):
        inside = load_stage(config, "qa_main")
    after = load_stage(config, "qa_main")
    assert inside.endpoint == "second"
    assert inside.model == before.model and inside.max_tokens == before.max_tokens
    assert after.endpoint == before.endpoint


def test_swap_ignores_stages_on_other_endpoints(tmp_path):
    config = ConfigStore(tmp_path)
    stage = load_stage(config, "qa_main")
    with swapped_endpoints({"없는-연결": "second"}):
        assert load_stage(config, "qa_main").endpoint == stage.endpoint
