"""사람이 편집하는 설정 파일의 단일 입출력 경계."""

from mailmgr.core.config.store import (
    ConfigBrokenError,
    ConfigError,
    ConfigStore,
    config_store,
    default_config_dir,
    default_config_store,
)

__all__ = [
    "ConfigBrokenError",
    "ConfigError",
    "ConfigStore",
    "config_store",
    "default_config_dir",
    "default_config_store",
]
