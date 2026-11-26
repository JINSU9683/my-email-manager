"""메일 해석 기본 생각 끔과 옛 기본값의 연속 승격."""

from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

import pytest

from mailmgr.app.assembly import LOCAL_ENDPOINT
from mailmgr.core.config import ConfigStore
from mailmgr.core.llm import default_chat_factory, load_stage
from mailmgr.core.llm.config import _MAIL_INTERPRETATION_V8
from mailmgr.core.llm.defaults import default_stages
from mailmgr.features.interpretation.domain.rules import parse_mail_reply


def previous_row(num_ctx: int = 16384) -> dict[str, Any]:
    row = asdict(replace(_MAIL_INTERPRETATION_V8, num_ctx=num_ctx))
    for key in ("stage", "system_prompt", "retry_prompt", "prompt_version", "retry_thinking"):
        row.pop(key)
    return row


def test_mail_interpretation_default_thinking_off_json(tmp_path: Path) -> None:
    stage = load_stage(ConfigStore(tmp_path), "mail_interpretation")
    assert (stage.thinking, stage.response_format, stage.max_tokens, stage.num_ctx) == (
        False,
        "json",
        2048,
        16384,
    )
    model = default_chat_factory(LOCAL_ENDPOINT, stage, None)
    assert model.reasoning is False and model.format == "json"
    assert parse_mail_reply('{"summary":"요약","relations":[]}', set()).summary == "요약"


def test_old_default_mail_interpretation_row_upgrades_to_thinking_off(tmp_path: Path) -> None:
    config = ConfigStore(tmp_path)
    config.set("llm.stages.mail_interpretation", previous_row())
    before = config.path("settings.yaml").read_bytes()
    stage = load_stage(config, "mail_interpretation")
    assert stage.thinking is False and stage.response_format == "json"
    expected = before.replace(b"thinking:\n", b"thinking: false\n").replace(
        b"response_format:\n", b'response_format: "json"\n'
    )
    assert config.path("settings.yaml").read_bytes() == expected
    assert load_stage(ConfigStore(tmp_path), "mail_interpretation") == stage


def test_old_8192_row_upgrades_through_both_steps(tmp_path: Path) -> None:
    config = ConfigStore(tmp_path)
    config.set("llm.stages.mail_interpretation", previous_row(8192))
    stage = load_stage(config, "mail_interpretation")
    assert (stage.num_ctx, stage.thinking, stage.response_format) == (16384, False, "json")
    assert config.get("llm.stages.mail_interpretation.num_ctx") == 16384
    assert config.get("llm.stages.mail_interpretation.thinking") is False
    assert config.get("llm.stages.mail_interpretation.response_format") == "json"


@pytest.mark.parametrize(
    "change",
    [
        {"endpoint": "company"},
        {"model": "custom"},
        {"effort": "low"},
        {"max_tokens": 1024},
        {"num_ctx": 32768},
        {"timeout": 120.0},
        {"retries": 0},
        {"thinking": True},
        {"thinking": False},
        {"response_format": "json"},
        {"tool_mode": "json"},
        {"retry_thinking": False},
        {"system_prompt": "사용자 지시"},
        {"retry_prompt": "사용자 재시도"},
    ],
)
def test_user_changed_mail_interpretation_row_is_kept(tmp_path: Path, change: dict[str, Any]) -> None:
    config = ConfigStore(tmp_path)
    row = previous_row(8192)
    for key, value in change.items():
        if key in {"system_prompt", "retry_prompt"}:
            suffix = ".retry" if key == "retry_prompt" else ""
            config.write_text(f"prompts/mail_interpretation{suffix}.md", value)
        else:
            row[key] = value
    config.set("llm.stages.mail_interpretation", row)
    before = config.path("settings.yaml").read_bytes()
    stage = load_stage(config, "mail_interpretation")
    assert stage.num_ctx == row["num_ctx"]
    assert config.path("settings.yaml").read_bytes() == before


def test_attachment_description_default_keeps_thinking(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("mailmgr.core.llm.gateway._ollama_supports_thinking", lambda *_: True)
    stage = default_stages()["attachment_description"]
    # 첨부 설명은 생각을 켠 채 쓴다(세부 보존). 사내·외부 연결도 서버 기본값(Nemotron 켬)을 따른다.
    assert stage.thinking is None and not stage.retry_thinking
    assert default_chat_factory(LOCAL_ENDPOINT, stage, None).reasoning is True


def test_default_upgrade_preserves_flow_yaml_comments_and_crlf(tmp_path: Path) -> None:
    config = ConfigStore(tmp_path)
    before = (
        "version: 1\r\n# 그대로\r\nllm:\r\n  stages:\r\n    mail_interpretation: "
        '{endpoint: "ollama", model: "gemma4:e4b", max_tokens: 2048, num_ctx: 8192, '
        "thinking: null, response_format: null} # 그대로\r\nviewer: {block_external_images: false}\r\n"
    ).encode()
    config.path("settings.yaml").write_bytes(before)
    assert load_stage(config, "mail_interpretation").thinking is False
    assert config.path("settings.yaml").read_bytes() == before.replace(
        b"num_ctx: 8192", b"num_ctx: 16384"
    ).replace(b"thinking: null", b"thinking: false").replace(
        b"response_format: null", b'response_format: "json"'
    )


def test_package_prompt_change_still_allows_both_default_upgrades(tmp_path: Path) -> None:
    config = ConfigStore(tmp_path)
    assert _MAIL_INTERPRETATION_V8.system_prompt != default_stages()["mail_interpretation"].system_prompt
    config.set("llm.stages.mail_interpretation", previous_row(8192))
    stage = load_stage(config, "mail_interpretation")
    assert (stage.num_ctx, stage.thinking, stage.response_format) == (16384, False, "json")
    assert stage.system_prompt == default_stages()["mail_interpretation"].system_prompt


@pytest.mark.parametrize("omit", ["thinking", "response_format"])
def test_partial_old_default_row_inherits_new_missing_field(tmp_path: Path, omit: str) -> None:
    config = ConfigStore(tmp_path)
    row = previous_row(8192)
    row.pop(omit)
    config.set("llm.stages.mail_interpretation", row)
    stage = load_stage(config, "mail_interpretation")
    assert (stage.num_ctx, stage.thinking, stage.response_format) == (16384, False, "json")
    assert config.errors() == []


def test_old_default_with_current_prompt_files_upgrades_both_steps(tmp_path: Path) -> None:
    config = ConfigStore(tmp_path)
    for suffix, text in (
        ("", default_stages()["mail_interpretation"].system_prompt),
        (".retry", default_stages()["mail_interpretation"].retry_prompt),
    ):
        config.write_text(f"prompts/mail_interpretation{suffix}.md", text)
    config.set("llm.stages.mail_interpretation", previous_row(8192))
    stage = load_stage(config, "mail_interpretation")
    assert (stage.num_ctx, stage.thinking, stage.response_format) == (16384, False, "json")
