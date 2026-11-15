"""GPU 여유 측정 어댑터. 작업 실행기는 주입된 숫자만 보고 대기 정책을 지킨다."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from time import monotonic, sleep
from typing import Any
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, build_opener

from mailmgr.core.config import ConfigStore, default_config_store
from mailmgr.core.jobs.gpu import GpuMemory, GpuUser
from mailmgr.core.llm import load_endpoint
from mailmgr.core.store.db import connect
from mailmgr.features.interpretation.adapters.ollama import unload_all

GB = 1024**3
REQUIRED_PREFIX = "gpu.required_gb."
MEASURED_PREFIX = "gpu.measured_gb."
# 화면 표시(Windows 데스크톱·브라우저)가 평소 쓰는 GPU 메모리 상한. 8GB GPU에서 약 0.8~1GB가 쓰이고
# 창이 많으면 1.5GB까지 늘 수 있다. 다른 프로그램이 이보다 많이 쓰면 사용자의 GPU 작업과 겹치므로
# 자른 추정이라도 비워 질 때까지 기다린다(GPU 임대의 목적).
DISPLAY_USAGE_GB = 1.5
# 내리기 요청 뒤 Ollama 목록에서 빠질 때까지 확인하는 시간. 실측(0.40.15)은 요청이 돌아올 때 이미 비어 있었다.
RECLAIM_SECONDS = 5.0


def _smi(query: str) -> str:
    return subprocess.run(  # noqa: S603 - 두 내부 호출의 고정 조회 인자만 받는다.
        ["nvidia-smi", query, "--format=csv,noheader,nounits"],  # noqa: S607
        capture_output=True,
        text=True,
        check=True,
        timeout=5,
        creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
    ).stdout


def gpu_memory(pids: set[int] | None = None, *, reserved_gb: float = 0) -> tuple[float, float] | None:
    """기본 CUDA 장치의 빈 메모리와 이 프로세스가 반환할 메모리(GB)를 읽는다."""
    try:
        free = float(_smi("--query-gpu=memory.free").splitlines()[0]) / 1024
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        return None
    own = 0.0
    try:
        for line in _smi("--query-compute-apps=pid,used_memory").splitlines():
            pid, memory = line.split(",", 1)
            if int(pid.strip()) in (pids if pids is not None else {os.getpid()}):
                own += float(memory.strip()) / 1024
    except (OSError, subprocess.SubprocessError, ValueError):
        # Windows WDDM의 N/A는 자식이 보낸 할당기 측정값으로 보완한다. 서버에는 torch를 올리지 않는다.
        own = reserved_gb
        torch = sys.modules.get("torch")
        if (pids is None or os.getpid() in pids) and torch is not None and torch.cuda.is_available():
            own += float(torch.cuda.memory_reserved()) / GB
    return free, own


def gpu_total_gb() -> float | None:
    """기본 CUDA 장치의 전체 메모리 용량(GB)."""
    try:
        return float(_smi("--query-gpu=memory.total").splitlines()[0]) / 1024
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        return None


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


def estimate_required(
    conn: Any,
    model: str,
    user: GpuUser = "ollama",
    *,
    config: ConfigStore | None = None,
    total_gb: float | None = None,
) -> tuple[float, bool] | None:
    """(필요량, 파일 크기로 추정했는지). 저장값(직접 입력·실측)은 자르지 않는다."""
    for prefix in (REQUIRED_PREFIX, MEASURED_PREFIX):
        saved = _saved(conn, prefix + model)
        if saved is not None:
            return saved, False
    if user == "embedding":
        return 3.0, False
    if user == "reranker":
        return (8.0 if "4B" in model else 1.0), False
    for entry in ollama_models(_url(config), "tags"):
        if entry.get("name") in {model, model + ":latest"}:
            estimate = float(entry.get("size", 0)) * 1.2 / GB
            # Ollama는 GPU에 다 못 올리는 부분을 CPU로 나눠 올린다. 파일이 아주 커도 비어 있는 GPU가
            # 줄 수 있는 양(전체 용량−여유 1GB)보다 더 기다리지 않는다.
            ceiling = None if total_gb is None else max(total_gb - 1, 0.0)
            if ceiling is not None and estimate > ceiling:
                return ceiling, True
            return estimate, True
    return None


def required_gb(
    conn: Any,
    model: str,
    user: GpuUser = "ollama",
    *,
    config: ConfigStore | None = None,
    total_gb: float | None = None,
) -> float | None:
    estimate = estimate_required(conn, model, user, config=config, total_gb=total_gb)
    return None if estimate is None else estimate[0]


def remember_ollama(conn: Any, model: str | None = None, *, config: ConfigStore | None = None) -> None:
    """로드된 모델의 실측을 기억한다. 사용자가 편집한 필요량은 덮어쓰지 않는다."""
    sizes = {
        str(entry.get("name") or entry.get("model") or ""): float(entry.get("size", 0))
        for entry in ollama_models(_url(config), "tags")
    }
    for entry in ollama_models(_url(config), "ps"):
        name = str(entry.get("name") or entry.get("model") or "")
        vram = float(entry.get("size_vram", 0))
        value = vram / GB
        if not name or value <= 0:
            continue
        # 일부만 GPU에 올라간 순간의 값은 모델의 필요량이 아니다. Ollama 0.40은 다 올라가도
        # `size`·`size_vram`을 모두 작게(4.7GB를 0.33GB로) 보고하므로 적재 크기로는 확인할 수 없다.
        # 파일 크기(조회 목록)를 모르면 기억하지 않는다.
        file_size = sizes.get(name) or sizes.get(name + ":latest") or 0.0
        if file_size <= 0 or vram < file_size / 2:
            continue
        key = model if model and name in {model, model + ":latest"} else name
        conn.execute(
            "INSERT INTO setting(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (MEASURED_PREFIX + key, json.dumps(value)),
        )


def _names(model: str) -> set[str]:
    return {model, model + ":latest"}


class GpuMonitor:
    def __init__(
        self,
        data_dir: Path,
        model: Callable[[GpuUser], str | None],
        *,
        config: ConfigStore | None = None,
        model_pid: Callable[[], int | None] | None = None,
        model_reserved: Callable[[], float] | None = None,
    ) -> None:
        self.config = config or default_config_store()
        self.data_dir, self.model = data_dir, model
        self.model_pid = model_pid
        self.model_reserved = model_reserved

    def check(self, user: GpuUser, model: str | None) -> GpuMemory | None:
        name = model or self.model(user)
        if name is None:
            return None
        child_pid = self.model_pid() if self.model_pid else None
        memory = (
            gpu_memory(
                {os.getpid(), child_pid}, reserved_gb=self.model_reserved() if self.model_reserved else 0
            )
            if child_pid is not None
            else gpu_memory()
        )
        if memory is None:
            return None
        conn = connect(self.data_dir / "mail.db", readonly=True)
        try:
            total = gpu_total_gb()
            estimate = estimate_required(conn, name, user, config=self.config, total_gb=total)
            if estimate is None:
                return None
            need, estimated = estimate
            # Ollama가 보고하는 크기(`size_vram`)는 믿지 않는다. 올라간 모델 이름만 보고, 빈 메모리는
            # nvidia-smi로만 잰다. 다른 Ollama 모델의 몫은 내린 뒤(reclaim) 다시 잰 값으로 확인한다.
            loaded = {
                str(entry.get("name") or entry.get("model") or "")
                for entry in ollama_models(_url(self.config), "ps")
            } - {""}
            same = _names(name) if user == "ollama" else set()
            available = memory[0] + memory[1]
            if estimated and total is not None and total - available <= DISPLAY_USAGE_GB:
                # 다른 프로그램의 몫이 화면 표시 수준이면 GPU는 이미 비울 수 있는 만큼 비어 있다. 파일 크기
                # 추정은 지금 낼 수 있는 양에 맞춰 더 기다리지 않는다(넘치는 부분은 Ollama가 CPU로 나눈다).
                # 자르지 않은 추정도 같다: 6.9GB 추정+여유 1GB가 빈 8GB GPU의 6.8GB를 넘어 30분 기다렸다.
                # 그보다 많이 쓰고 있으면 추정 그대로 두어 그 프로그램이 끝나기를 기다린다.
                need = min(need, max(available - 1 - 1e-6, 0.0))
            return GpuMemory(
                need, available, model_loaded=bool(loaded & same), reclaimable=bool(loaded - same)
            )
        finally:
            conn.close()

    def reclaim(self) -> None:
        """이 앱이 회수할 수 있는 로컬 Ollama 모델을 모두 내리고 목록에서 빠질 때까지 짧게 확인한다.

        실패해도 예외를 내지 않는다. 임대는 다시 잰 빈 메모리로 판단하고, 모자라면 평소처럼 기다린다.
        """
        url = _url(self.config)
        unload_all(url)
        deadline = monotonic() + RECLAIM_SECONDS
        while ollama_models(url, "ps") and monotonic() < deadline:
            sleep(0.1)
