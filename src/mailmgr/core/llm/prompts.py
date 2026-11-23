"""프롬프트 내용 해시와 사용한 버전의 불변 스냅샷."""

import hashlib
import re
from datetime import UTC, datetime
from typing import Any

from mailmgr.core.config import ConfigStore
from mailmgr.core.llm.config import StageConfig


def prompt_version(system: str | None, retry: str | None) -> str:
    return hashlib.sha256(((system or "") + "\0" + (retry or "")).encode("utf-8")).hexdigest()[:12]


def remember_prompt(config: ConfigStore, stage: StageConfig, at: str | None = None) -> None:
    version = prompt_version(stage.system_prompt, stage.retry_prompt)
    directory = config.path(f".history/{stage.stage}")
    with config.locked():
        if directory.exists() and any(directory.glob(f"*-{version}.md")):
            return
        stamp = at or datetime.now(UTC).isoformat()
        stamp = re.sub(r"[^0-9TZ]", "", stamp)
        text = stage.system_prompt or ""
        if stage.retry_prompt:
            text += "\n\n---retry---\n\n" + stage.retry_prompt
        config._atomic_write(f".history/{stage.stage}/{stamp}-{version}.md", text)


def history(config: ConfigStore, stage: str) -> list[dict[str, Any]]:
    from mailmgr.core.llm.config import _stage_rows
    from mailmgr.core.llm.defaults import default_stages

    _stage_rows(config, stage)
    default = default_stages().get(stage)
    default_version = prompt_version(default.system_prompt, default.retry_prompt) if default else None
    directory = config.path(f".history/{stage}")
    result = []
    for path in sorted(directory.glob("*.md"), reverse=True):
        stamp, _, version = path.stem.rpartition("-")
        try:
            created_at = datetime.strptime(stamp[:15], "%Y%m%dT%H%M%S").replace(tzinfo=UTC).isoformat()
        except ValueError:
            created_at = stamp
        text = config.read_text(str(path.relative_to(config.config_dir.resolve())))
        system, separator, retry = text.partition("\n\n---retry---\n\n")
        result.append(
            dict(
                id=path.name,
                created_at=created_at,
                version=version,
                is_default=version == default_version,
                content=text,
                action="prompt",
                before={},
                after=dict(
                    system_prompt=system, retry_prompt=retry if separator else None, prompt_version=version
                ),
            )
        )
    return result
