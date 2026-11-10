"""무거운 모델을 올리지 않는 환경 점검. 점검 자체는 Outlook을 실행하지 않는다."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any
from urllib.request import urlopen

from mailmgr.app.gpu import gpu_memory
from mailmgr.core.outlook import outlook_running
from mailmgr.features.attachments.adapters.office_com import installed as office_installed

REQUIRED_MODELS = ("gemma4:e4b", "qwen3-vl:8b-instruct")


def gpu_info() -> list[dict[str, Any]]:
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        ).stdout
        return [
            {"name": name.strip(), "vram_bytes": int(memory.strip()) * 1024**2}
            for line in out.splitlines()
            if line.strip()
            for name, memory in [line.rsplit(",", 1)]
        ]
    except (OSError, subprocess.SubprocessError, ValueError):
        return []


def outlook_installed() -> bool:
    if sys.platform != "win32":
        return False
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, r"Outlook.Application\CLSID"):
            return True
    except OSError:
        return False


def ollama_status(base_url: str = "http://127.0.0.1:11434") -> dict[str, Any]:
    try:
        with urlopen(base_url.rstrip("/") + "/api/tags", timeout=5) as response:  # noqa: S310 - 설정된 endpoint
            models = [m["name"] for m in json.load(response).get("models", [])]
        missing = [name for name in REQUIRED_MODELS if name not in models]
        return {"running": True, "models": models, "missing": missing}
    except (OSError, ValueError, KeyError):
        return {"running": False, "models": [], "missing": list(REQUIRED_MODELS)}


def inspect_environment(data_dir: Path, ollama_url: str) -> dict[str, Any]:
    gpus = gpu_info()
    memory_check = gpu_memory() if gpus else None
    installed, running = outlook_installed(), outlook_running()
    ollama = ollama_status(ollama_url)
    free = shutil.disk_usage(data_dir).free
    items = [
        {
            "name": "GPU",
            "status": "ok" if gpus else "warning",
            "detail": (
                ", ".join(f"{g['name']} · {g['vram_bytes'] / 1024**3:.1f}GB" for g in gpus)
                or "NVIDIA GPU를 찾지 못했습니다. 드라이버와 nvidia-smi를 확인하세요."
            )
            + (
                f" · 빈 메모리 {memory_check[0]:.1f}GB"
                if memory_check is not None
                else " · GPU 여유 확인을 생략하고 진행합니다."
            ),
        },
        {
            "name": "Outlook",
            "status": "ok" if installed and running else "warning",
            "detail": (
                "설치됨 · " + ("실행 중" if running else "꺼져 있음. 폴더 불러오기에서 자동 실행합니다.")
            )
            if installed
            else "기존 Outlook이 설치되어 있지 않습니다. PST만 사용할 수 있습니다.",
        },
        {
            "name": "Ollama",
            "status": "ok" if ollama["running"] and not ollama["missing"] else "problem",
            "detail": ("실행 중" if ollama["running"] else "Ollama를 실행하세요")
            + (
                " · 없는 모델: " + ", ".join(f"ollama pull {m}" for m in ollama["missing"])
                if ollama["missing"]
                else " · 필요한 모델 준비됨"
            ),
        },
        {
            "name": "데이터 폴더",
            "status": "ok" if free >= 10 * 1024**3 else "warning",
            "detail": f"{data_dir} · 여유 {free / 1024**3:.1f}GB. PST와 모델 크기 이상의 여유를 확보하세요.",
        },
    ]
    for name, available in office_installed().items():
        items.append(
            {
                "name": {"word": "Word", "excel": "Excel", "powerpoint": "PowerPoint"}[name],
                "status": "ok" if available else "warning",
                "detail": "Office 보안 문서 처리 가능"
                if available
                else "미설치 · 필요한 문서는 Office 대기로 남습니다.",
            }
        )
    return {
        "items": items,
        "gpus": gpus,
        "ollama": ollama,
        "free_bytes": free,
        "data_dir": str(data_dir),
        "gpu_memory_check": memory_check is not None,
    }
