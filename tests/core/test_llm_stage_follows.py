from dataclasses import replace

from mailmgr.core.config import ConfigStore
from mailmgr.core.llm.config import load_endpoint, load_stage, save_endpoint, save_stage


def test_route_stage_follows_coverage_until_saved(tmp_path):
    config = ConfigStore(tmp_path)
    default = load_stage(config, "qa_route")
    assert (default.endpoint, default.model, default.max_tokens, default.timeout) == (
        "ollama",
        "gemma4:e4b",
        256,
        30,
    )
    assert default.response_format == "json" and default.temperature == 0.0 and not default.thinking
    remote = replace(load_endpoint(config, "ollama"), name="remote", base_url="http://127.0.0.1:9/v1")
    save_endpoint(config, remote)
    save_stage(config, replace(load_stage(config, "qa_coverage"), endpoint="remote", model="big"))
    followed = load_stage(config, "qa_route")
    assert (followed.endpoint, followed.model) == ("remote", "big")
    assert followed.max_tokens == 256 and followed.response_format == "json"
    save_stage(config, replace(followed, endpoint="ollama", model="small"))
    assert (load_stage(config, "qa_route").endpoint, load_stage(config, "qa_route").model) == (
        "ollama",
        "small",
    )
