"""이슈 카드 단계(thread_card_issues) 기본값·따르기·설정 API 묶음을 검증한다."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from fastapi.testclient import TestClient

from mailmgr.app.config import Settings
from mailmgr.app.server import create_app
from mailmgr.core.config import ConfigStore
from mailmgr.core.llm.config import Endpoint, EndpointKind, load_stage, save_endpoint, save_stage


def test_issue_stage_follows_thread_card_endpoint(tmp_path: Path) -> None:
    config = ConfigStore(tmp_path)
    save_endpoint(config, Endpoint("nvidia", EndpointKind.OPENAI, "http://127.0.0.1:8767/v1"))
    save_stage(
        config,
        replace(
            load_stage(config, "thread_card"),
            endpoint="nvidia",
            model="nvidia/nemotron-3.5-super-vl-120b-a12b",
        ),
    )
    st = load_stage(config, "thread_card_issues")
    assert (st.endpoint, st.model) == ("nvidia", "nvidia/nemotron-3.5-super-vl-120b-a12b")
    assert (st.num_ctx, st.max_tokens, st.thinking, st.retry_thinking) == (65536, 8192, False, False)
    assert st.response_format is None


def test_issue_stage_local_defaults(tmp_path: Path) -> None:
    config = ConfigStore(tmp_path)
    st = load_stage(config, "thread_card_issues")
    assert (st.endpoint, st.num_ctx, st.max_tokens) == ("ollama", 16384, 3072)
    assert (st.thinking, st.retry_thinking, st.response_format) == (False, False, None)
    assert st.system_prompt and st.retry_prompt


def test_issue_stage_is_tool_stage_in_settings_api(tmp_path: Path) -> None:
    app = create_app(Settings(data_dir=tmp_path, web_dist=tmp_path / "no-web"))
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        rows = client.get("/api/llm/stages").json()["items"]
        row = next(s for s in rows if s["stage"] == "thread_card_issues")
        assert row["group"] == "agent"
