"""앱 설정. 서버 주소는 127.0.0.1로 고정하고 포트·데이터 폴더·개발 모드만 바꿀 수 있다."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from mailmgr.core.config import default_config_dir

# 다른 기기에서 접근하지 못하게 루프백에만 바인딩한다(SECURITY.md). 설정으로 바꿀 수 없다.
BIND_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
DEV_WEB_PORT = 5173  # Vite 개발 서버


def _default_data_dir() -> Path:
    if directory := os.environ.get("MAILMGR_DATA_DIR"):
        return Path(directory)
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(base) / "MailManager"


def _default_web_dist() -> Path:
    # src/mailmgr/app/config.py → 저장소 루트/web/dist
    return Path(__file__).resolve().parents[3] / "web" / "dist"


@dataclass(frozen=True)
class Settings:
    port: int = DEFAULT_PORT
    data_dir: Path = field(default_factory=_default_data_dir)
    web_dist: Path = field(default_factory=_default_web_dist)
    dev: bool = False
    config_dir: Path = field(default_factory=default_config_dir)

    @property
    def allowed_hosts(self) -> frozenset[str]:
        return frozenset({f"{BIND_HOST}:{self.port}", f"localhost:{self.port}"})

    @property
    def allowed_origins(self) -> frozenset[str]:
        origins = {f"http://{host}" for host in self.allowed_hosts}
        if self.dev:
            origins |= {f"http://{BIND_HOST}:{DEV_WEB_PORT}", f"http://localhost:{DEV_WEB_PORT}"}
        return frozenset(origins)

    @classmethod
    def from_env(cls) -> Settings:
        """환경 변수 MAILMGR_PORT, MAILMGR_DATA_DIR, MAILMGR_DEV로 기본값을 바꾼다."""
        kwargs: dict[str, object] = {}
        if port := os.environ.get("MAILMGR_PORT"):
            kwargs["port"] = int(port)
        if data_dir := os.environ.get("MAILMGR_DATA_DIR"):
            kwargs["data_dir"] = Path(data_dir)
        if config_dir := os.environ.get("MAILMGR_CONFIG_DIR"):
            kwargs["config_dir"] = Path(config_dir)
        if os.environ.get("MAILMGR_DEV") == "1":
            kwargs["dev"] = True
        return cls(**kwargs)  # type: ignore[arg-type]
