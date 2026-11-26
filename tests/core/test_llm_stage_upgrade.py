"""첨부 설명 문맥 기본값 승격은 사용자 설정을 보존한다."""

from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

import pytest

from mailmgr.core.config import ConfigStore
from mailmgr.core.llm import LLM_MIGRATIONS, load_stage
from mailmgr.core.llm.config import _INTERPRETATION_V8
from mailmgr.core.llm.defaults import default_stages
from mailmgr.core.store import Store

# YAML 승격 시험도 실행 중 기본값이 아닌, 승격 전 기본값으로 행을 만든다.
YAML_NUM_CTX_DEFAULTS = {
    name: replace(stage, num_ctx=16384, retry_thinking=name == "mail_interpretation")
    for name, stage in _INTERPRETATION_V8.items()
}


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
    assert load_stage(config, "mail_interpretation").num_ctx == 16384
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
        data.pop("retry_thinking")
        data.pop("temperature")
        data.pop("thinking_budget")
        columns = ",".join(data)
        placeholders = ",".join("?" for _ in data)
        c.execute(f"INSERT INTO llm_stage({columns}) VALUES({placeholders})", tuple(data.values()))
        store.migrate(LLM_MIGRATIONS)
        assert c.execute("SELECT num_ctx FROM llm_stage").fetchone()[0] == expected
        assert not store.migrate(LLM_MIGRATIONS)
    finally:
        store.close()


def test_default_thread_card_stage_and_aligned_num_ctx(tmp_path: Path) -> None:
    stage = load_stage(ConfigStore(tmp_path), "thread_card")
    assert (stage.endpoint, stage.model, stage.max_tokens, stage.num_ctx) == (
        "ollama",
        "gemma4:e4b",
        3072,
        16384,
    )
    assert stage.thinking is False and stage.response_format == "json"
    assert stage.system_prompt and stage.retry_prompt
    assert all(
        default_stages()[name].num_ctx == 16384
        for name in ("image_summary", "attachment_description", "mail_interpretation", "thread_card")
    )


def test_default_thread_card_detail_stage(tmp_path: Path) -> None:
    stage = load_stage(ConfigStore(tmp_path), "thread_card_detail")
    assert (stage.endpoint, stage.model, stage.max_tokens, stage.num_ctx) == (
        "ollama",
        "gemma4:e4b",
        1024,
        16384,
    )
    assert stage.system_prompt and stage.retries == 2
    assert stage.thinking is False and stage.response_format is None


CUSTOMIZATIONS = [
    {},
    {"endpoint": "company"},
    {"model": "custom"},
    {"effort": "low"},
    {"max_tokens": 1024},
    {"num_ctx": 32768},
    {"timeout": 120.0},
    {"retries": 0},
    {"thinking": True},
    {"response_format": "json"},
    {"tool_mode": "json"},
    {"system_prompt": "사용자 지시"},
    {"retry_prompt": "사용자 재시도"},
]


@pytest.mark.parametrize("name", ["image_summary", "mail_interpretation"])
@pytest.mark.parametrize("custom", CUSTOMIZATIONS)
def test_saved_stage_num_ctx_is_kept(tmp_path: Path, name: str, custom: dict[str, Any]) -> None:
    config = ConfigStore(tmp_path)
    old = replace(
        YAML_NUM_CTX_DEFAULTS[name], num_ctx=8192, **{k: v for k, v in custom.items() if k != "num_ctx"}
    )
    old = replace(old, num_ctx=custom.get("num_ctx", 8192))
    row = asdict(old)
    for key, suffix in (("system_prompt", ""), ("retry_prompt", ".retry")):
        config.write_text(f"prompts/{name}{suffix}.md", row.pop(key))
    row.pop("stage")
    row.pop("prompt_version")
    config.set("llm.stages", {name: row})
    path = config.path("settings.yaml")
    before = path.read_bytes()
    stage = load_stage(config, name)
    expected_ctx = custom.get("num_ctx", 8192) if custom else 16384
    assert stage.num_ctx == expected_ctx
    expected = before if custom else before.replace(b"num_ctx: 8192", b"num_ctx: 16384")
    if not custom and name == "mail_interpretation":
        expected = expected.replace(b"thinking:\n", b"thinking: false\n").replace(
            b"response_format:\n", b'response_format: "json"\n'
        )
    assert path.read_bytes() == expected
    assert load_stage(ConfigStore(tmp_path), name) == stage


@pytest.mark.parametrize("name", ["image_summary", "mail_interpretation"])
@pytest.mark.parametrize(
    "custom",
    [c for c in CUSTOMIZATIONS if "tool_mode" not in c]
    + [
        {"system_prompt": None},
        {"retry_prompt": None},
        {"prompt_version": "edited"},
    ],
)
def test_stored_default_rows_of_interpretation_stages_upgraded_to_16384(
    tmp_path: Path, name: str, custom: dict[str, Any]
) -> None:
    store = Store(tmp_path)
    try:
        store.migrate([m for m in LLM_MIGRATIONS if m.version <= 8])
        c = store.writer
        for endpoint in ("ollama", "company"):
            c.execute(
                "INSERT INTO llm_endpoint VALUES(?, 'openai', 'http://127.0.0.1:11434', '[]', NULL)",
                (endpoint,),
            )
        old = _INTERPRETATION_V8[name]
        row = asdict(replace(old, **custom))
        row.pop("tool_mode")
        row.pop("retry_thinking")
        row.pop("temperature")  # 옛 DB에는 없는 열
        row.pop("thinking_budget")
        c.execute(
            f"INSERT INTO llm_stage({','.join(row)}) VALUES({','.join('?' for _ in row)})",
            tuple(row.values()),
        )
        store.migrate(LLM_MIGRATIONS)
        expected = (
            custom.get("num_ctx", 8192)
            if custom and custom not in ({"system_prompt": None}, {"retry_prompt": None})
            else 16384
        )
        assert c.execute("SELECT num_ctx FROM llm_stage WHERE stage=?", (name,)).fetchone()[0] == expected
        assert not store.migrate(LLM_MIGRATIONS)
    finally:
        store.close()


@pytest.mark.parametrize("name", ["image_summary", "mail_interpretation"])
def test_interpretation_upgrade_changes_only_yaml_number(tmp_path: Path, name: str) -> None:
    config = ConfigStore(tmp_path)
    before = (
        f"version: 1\r\n# 사용자 주석\r\nllm:\r\n  stages:\r\n    {name}: "
        '{endpoint: "ollama", model: "gemma4:e4b", num_ctx: 8192}\r\n'
    ).encode()
    config.path("settings.yaml").write_bytes(before)
    assert load_stage(config, name).num_ctx == 16384
    assert config.path("settings.yaml").read_bytes() == before.replace(b"num_ctx: 8192", b"num_ctx: 16384")


def test_package_prompt_change_does_not_block_old_default_num_ctx_upgrade(tmp_path: Path) -> None:
    config = ConfigStore(tmp_path)
    old = _INTERPRETATION_V8["mail_interpretation"]
    assert old.system_prompt != default_stages()["mail_interpretation"].system_prompt
    row = asdict(old)
    for key in ("stage", "system_prompt", "retry_prompt", "prompt_version", "retry_thinking"):
        row.pop(key)
    config.set("llm.stages.mail_interpretation", row)
    stage = load_stage(config, "mail_interpretation")
    assert stage.num_ctx == 16384
    assert stage.system_prompt == default_stages()["mail_interpretation"].system_prompt
