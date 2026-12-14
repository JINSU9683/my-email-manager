"""옛 mail.db 설정의 한 번 내보내기. 옛 표는 되돌리기를 위해 그대로 둔다."""

import json
import re
import sqlite3
from dataclasses import replace
from io import StringIO
from typing import Any

from ruamel.yaml import YAML

from mailmgr.core.config import ConfigStore
from mailmgr.core.config.models import SettingsDocument
from mailmgr.core.llm import StageConfig
from mailmgr.core.llm.defaults import default_stages
from mailmgr.core.llm.prompts import prompt_version
from mailmgr.core.store import now_utc
from mailmgr.features.triage.user_rules import RulesDocument

SETTING_KEYS = (
    "viewer.block_external_images",
    "mailbox.show_interpretation_pending",
    "attachments.office",
    "attachments.office_enabled",
    "attachments.skip_extensions",
    "interpretation.window",
    "people.detail_min_direct",
    "people.input_chars",
)


def export_legacy(conn: sqlite3.Connection, config: ConfigStore) -> bool:
    with config.locked():
        if config.path("settings.yaml").exists():
            return False
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "llm_stage" not in tables:
            return False
        settings: dict[str, Any] = {"version": 1}
        llm: dict[str, Any] = {"endpoints": [], "models": [], "stages": {}}
        settings["llm"] = llm
        defaults = default_stages()
        for r in conn.execute("SELECT * FROM llm_endpoint ORDER BY name"):
            row = dict(r)
            row.pop("allowed", None)
            llm["endpoints"].append(row)
        for r in conn.execute("SELECT * FROM llm_model ORDER BY id"):
            llm["models"].append(dict(r))

        def archive(st: StageConfig, at: str) -> None:
            version = prompt_version(st.system_prompt, st.retry_prompt)
            stamp = re.sub(r"[^0-9TZ]", "", at)
            text = st.system_prompt or ""
            if st.retry_prompt:
                text += "\n\n---retry---\n\n" + st.retry_prompt
            config._atomic_write(f".history/{st.stage}/{stamp}-{version}.md", text)

        for row in conn.execute("SELECT * FROM llm_stage ORDER BY stage"):
            data = dict(row)
            if data["thinking"] is not None:
                data["thinking"] = bool(data["thinking"])
            st = StageConfig(**data)
            default = defaults.get(st.stage)
            for suffix, field in (("", "system_prompt"), (".retry", "retry_prompt")):
                value = getattr(st, field)
                fallback = getattr(default, field) if default else None
                # 이전 코드 기본값을 DB의 NULL에 넣던 동작을 패키지 기본값으로 대체한다.
                if value is not None and value != fallback:
                    config._atomic_write(f"prompts/{st.stage}{suffix}.md", value)
            for key in ("stage", "system_prompt", "retry_prompt", "prompt_version"):
                data.pop(key)
            llm["stages"][st.stage] = data
            archive(
                replace(
                    st,
                    system_prompt=st.system_prompt
                    if st.system_prompt is not None
                    else (default.system_prompt if default else None),
                    retry_prompt=st.retry_prompt
                    if st.retry_prompt is not None
                    else (default.retry_prompt if default else None),
                ),
                now_utc(),
            )
        for row in conn.execute("SELECT * FROM llm_stage_history ORDER BY id"):
            for column in ("before_config", "after_config"):
                data = json.loads(row[column])
                default = defaults.get(row["stage"])
                archive(
                    StageConfig(
                        stage=row["stage"],
                        endpoint=data.get("endpoint", "ollama"),
                        model=data.get("model", ""),
                        system_prompt=data.get("system_prompt")
                        if data.get("system_prompt") is not None
                        else (default.system_prompt if default else None),
                        retry_prompt=data.get("retry_prompt")
                        if data.get("retry_prompt") is not None
                        else (default.retry_prompt if default else None),
                    ),
                    row["created_at"],
                )
        for row in conn.execute("SELECT key,value FROM setting"):
            if row["key"] not in SETTING_KEYS:
                continue
            node = settings
            parts = row["key"].split(".")
            for part in parts[:-1]:
                node = node.setdefault(part, {})
            node[parts[-1]] = json.loads(row["value"])
        rules: dict[str, Any] = {"version": 1, "next_id": 1, "rules": []}
        sequence = conn.execute("SELECT seq FROM sqlite_sequence WHERE name='user_rule'").fetchone()
        if sequence:
            rules["next_id"] = int(sequence[0]) + 1
        for row in conn.execute("SELECT * FROM user_rule ORDER BY position,id"):
            data = dict(row)
            data.pop("position")
            data["enabled"] = bool(data["enabled"])
            for key in ("conditions", "exceptions"):
                data[key] = json.loads(data[key])
            rules["rules"].append(data)
            rules["next_id"] = max(rules["next_id"], data["id"] + 1)
        SettingsDocument.model_validate(settings)
        RulesDocument.model_validate(rules)
        for name, doc in (("rules.yaml", rules), ("settings.yaml", settings)):
            if name == "rules.yaml" and config.path(name).exists():
                continue
            stream = StringIO()
            yaml = YAML(typ="rt")
            yaml.allow_unicode = True
            yaml.dump(doc, stream)
            config._atomic_write(name, stream.getvalue())
        conn.execute(
            "INSERT INTO setting(key,value) VALUES('config.exported_v1',?)"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (str(config.config_dir),),
        )
        return True
