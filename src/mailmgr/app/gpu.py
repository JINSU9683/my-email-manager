"""GPU 여유 측정 어댑터. 작업 실행기는 주입된 숫자만 보고 대기 정책을 지킨다."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, build_opener

from mailmgr.core.config import ConfigStore, default_config_store
from mailmgr.core.jobs.gpu import GpuMemory, GpuUser
from mailmgr.core.llm import load_endpoint
from mailmgr.core.store.db import connect

GB = 1024**3
REQUIRED_PREFIX = "gpu.required_gb."
MEASURED_PREFIX = "gpu.measured_gb."


def _smi(query: str) -> str:
    return subprocess.run(  # noqa: S603 - 두 내부 호출의 고정 조회 인자만 받는다.
        ["nvidia-smi", query, "--format=csv,noheader,nounits"],  # noqa: S607
        capture_output=True,
        text=True,
        check=True,
        timeout=5,
        creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
    ).stdout


def gpu_memory() -> tuple[float, float] | None:
    """기본 CUDA 장치의 빈 메모리와 이 프로세스가 반환할 메모리(GB)를 읽는다."""
    try:
        free = float(_smi("--query-gpu=memory.free").splitlines()[0]) / 1024
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        return None
    own = 0.0
    try:
        for line in _smi("--query-compute-apps=pid,used_memory").splitlines():
            pid, memory = line.split(",", 1)
            if int(pid.strip()) == os.getpid():
                own += float(memory.strip()) / 1024
    except (OSError, subprocess.SubprocessError, ValueError):
        # Windows WDDM에서는 프로세스 사용량이 N/A일 수 있다. 이미 적재한 torch만 조회한다.
        torch = sys.modules.get("torch")
        if torch is not None and torch.cuda.is_available():
            own = float(torch.cuda.memory_reserved()) / GB
    return free, own


def ollama_models(base_url: str, path: str) -> list[dict[str, Any]]:
    parts = urlsplit(base_url)
    if parts.scheme not in {"http", "https"} or parts.hostname not in {"127.0.0.1", "localhost", "::1"}:
        return []
    try:
        with build_opener(ProxyHandler({})).open(
            f"{parts.scheme}://{parts.netloc}/api/{path}", timeout=2
        ) as response:
            return list(json.load(response).get("models", []))
    except (OSError, ValueError, TypeError):
        return []


def _url(config: ConfigStore | None = None) -> str:
    return load_endpoint(config or default_config_store(), "ollama").base_url


def _saved(conn: Any, key: str) -> float | None:
    row = conn.execute("SELECT value FROM setting WHERE key=?", (key,)).fetchone()
    return float(json.loads(row[0])) if row else None


def required_gb(
    conn: Any, model: str, user: GpuUser = "ollama", *, config: ConfigStore | None = None
) -> float | None:
    for prefix in (REQUIRED_PREFIX, MEASURED_PREFIX):
        saved = _saved(conn, prefix + model)
        if saved is not None:
            return saved
    if user == "embedding":
        return 3.0
    if user == "reranker":
        return 8.0 if "4B" in model else 1.0
    for entry in ollama_models(_url(config), "tags"):
        if entry.get("name") in {model, model + ":latest"}:
            return float(entry.get("size", 0)) * 1.2 / GB
    return None


def remember_ollama(conn: Any, model: str | None = None, *, config: ConfigStore | None = None) -> None:
    """로드된 모델의 실측을 기억한다. 사용자가 편집한 필요량은 덮어쓰지 않는다."""
    for entry in ollama_models(_url(config), "ps"):
        name = str(entry.get("name") or entry.get("model") or "")
        value = float(entry.get("size_vram", 0)) / GB
        if name and value > 0:
            key = model if model and name in {model, model + ":latest"} else name
            conn.execute(
                "INSERT INTO setting(key,value) VALUES (?,?)"
                " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (MEASURED_PREFIX + key, json.dumps(value)),
            )


class GpuMonitor:
    def __init__(
        self, data_dir: Path, model: Callable[[GpuUser], str | None], *, config: ConfigStore | None = None
    ) -> None:
        self.config = config or default_config_store()
        self.data_dir, self.model = data_dir, model

    def check(self, user: GpuUser, model: str | None) -> GpuMemory | None:
        name = model or self.model(user)
        if name is None:
            return None
        memory = gpu_memory()
        if memory is None:
            return None
        conn = connect(self.data_dir / "mail.db", readonly=True)
        try:
            need = required_gb(conn, name, user, config=self.config)
            if need is None:
                return None
            own_ollama = sum(
                float(m.get("size_vram", 0)) / GB for m in ollama_models(_url(self.config), "ps")
            )
            return GpuMemory(need, memory[0] + memory[1] + own_ollama)
        finally:
            conn.close()
