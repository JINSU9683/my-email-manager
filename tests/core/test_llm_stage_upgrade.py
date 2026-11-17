"""첨부 설명 문맥 기본값 승격은 사용자 설정을 보존한다."""

from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

import pytest

from mailmgr.core.config import ConfigStore
from mailmgr.core.llm import LLM_MIGRATIONS, load_stage
from mailmgr.core.llm.defaults import default_stages
from mailmgr.core.store import Store


def old_row() -> dict[str, Any]:
    return dict(
        endpoint="ollama",
        model="gemma4:e4b",
        effort=None,
        max_tokens=2048,
        num_ctx=8192,
        timeout=600.0,
        retries=2,
        thinking=None,
        response_format=None,
        tool_mode="native",
    )


def test_attachment_description_default_num_ctx_16384(tmp_path: Path) -> None:
    config = ConfigStore(tmp_path)
    assert default_stages()["attachment_description"].num_ctx == 16384
    assert load_stage(config, "attachment_description").num_ctx == 16384
    assert load_stage(config, "mail_interpretation").num_ctx == 8192
    assert not config.path("settings.yaml").exists()


def test_stage_upgrade_preserves_yaml_format_and_other_values(tmp_path: Path) -> None:
    config = ConfigStore(tmp_path)
    before = (
        'version: 1\r\nprofile: {names: ["사용자"]}  # 그대로\r\n'
        "llm:\r\n  stages:\r\n    attachment_description: "
        '{endpoint: "ollama", model: "gemma4:e4b", max_tokens: 2048, num_ctx: 8192}\r\n'
    ).encode()
    config.path("settings.yaml").parent.mkdir(parents=True, exist_ok=True)
    config.path("settings.yaml").write_bytes(before)
    assert load_stage(config, "attachment_description").num_ctx == 16384
    assert config.path("settings.yaml").read_bytes() == before.replace(b"num_ctx: 8192", b"num_ctx: 16384")


@pytest.mark.parametrize(
    ("field", "value"),
    [
        (None, None),
        ("endpoint", "company"),
        ("model", "custom"),
        ("effort", "low"),
        ("max_tokens", 1024),
        ("num_ctx", 32768),
        ("timeout", 120.0),
        ("retries", 1),
        ("thinking", False),
        ("response_format", "json"),
        ("tool_mode", "json"),
        ("system_prompt", "사용자 지시문"),
        ("retry_prompt", "사용자 재시도 지시문"),
    ],
)
def test_stored_default_stage_row_upgraded_but_customized_row_kept(
    tmp_path: Path, field: str | None, value: Any
) -> None:
    config = ConfigStore(tmp_path)
    row = old_row()
    if field in {"system_prompt", "retry_prompt"}:
        suffix = ".retry" if field == "retry_prompt" else ""
        config.write_text(f"prompts/attachment_description{suffix}.md", value)
    elif field:
        row[field] = value
    config.set(
        "llm.stages",
        {"attachment_description": row, "other": dict(endpoint="ollama", model="m", num_ctx=8192)},
    )
    path = config.path("settings.yaml")
    # 기존 저장 경로가 만든 파일에 주석과 다른 설정도 둔다.
    path.write_text(
        path.read_text("utf-8") + "# 사용자 주석\nviewer: {block_external_images: false}\n",
        "utf-8",
        newline="\n",
    )
    before = path.read_bytes()
    stage = load_stage(config, "attachment_description")
    expected = before.replace(b"num_ctx: 8192", b"num_ctx: 16384", 1) if field is None else before
    assert stage.num_ctx == (16384 if field is None else row["num_ctx"])
    assert path.read_bytes() == expected
    assert config.get("llm.stages.attachment_description") == {**row, "num_ctx": stage.num_ctx}
    # 같은 프로세스의 재읽기와 재시작 모두 승격을 반복하지 않는다.
    assert load_stage(config, "attachment_description") == stage
    assert load_stage(ConfigStore(tmp_path), "attachment_description") == stage
    assert path.read_bytes() == expected


@pytest.mark.parametrize(
    ("custom", "expected"),
    [
        ({}, 16384),
        ({"system_prompt": None}, 16384),
        ({"model": "custom"}, 8192),
        ({"effort": "low"}, 8192),
        ({"max_tokens": 1024}, 8192),
        ({"num_ctx": 32768}, 32768),
        ({"timeout": 120.0}, 8192),
        ({"retries": 0}, 8192),
        ({"thinking": False}, 8192),
        ({"response_format": "json"}, 8192),
        ({"system_prompt": "사용자 지시"}, 8192),
        ({"retry_prompt": "사용자 재시도"}, 8192),
        ({"prompt_version": "edited"}, 8192),
    ],
)
def test_legacy_stage_upgrade_before_yaml_export(
    tmp_path: Path, custom: dict[str, Any], expected: int
) -> None:
    store = Store(tmp_path)
    try:
        store.migrate([m for m in LLM_MIGRATIONS if m.version <= 7])
        c = store.writer
        c.execute("INSERT INTO llm_endpoint VALUES('ollama','openai','http://127.0.0.1:11434','[]',NULL)")
        data = asdict(replace(default_stages()["attachment_description"], **{"num_ctx": 8192, **custom}))
        data.pop("tool_mode")  # 옛 DB에는 도구 방식 열이 없었다.
        columns = ",".join(data)
        placeholders = ",".join("?" for _ in data)
        c.execute(f"INSERT INTO llm_stage({columns}) VALUES({placeholders})", tuple(data.values()))
        store.migrate(LLM_MIGRATIONS)
        assert c.execute("SELECT num_ctx FROM llm_stage").fetchone()[0] == expected
        assert not store.migrate(LLM_MIGRATIONS)
    finally:
        store.close()
