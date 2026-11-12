"""메일 본문의 표시 설정."""

from mailmgr.core.config import ConfigStore

KEY = "viewer.block_external_images"


def viewer_settings(config: ConfigStore) -> dict[str, bool]:
    return {"block_external_images": config.get(KEY, False)}


def save_viewer_settings(config: ConfigStore, block: bool) -> dict[str, bool]:
    config.set(KEY, block)
    return viewer_settings(config)
