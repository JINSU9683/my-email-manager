"""Ollama 모델 내리기(`keep_alive: 0`). 8GB GPU에 다음 단계 모델을 올리기 위해 쓴다."""

from __future__ import annotations

import json
import urllib.request
from urllib.parse import urlsplit

LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost"})


def unload(base_url: str, model: str, timeout: float = 10) -> bool:
    """`base_url`은 OpenAI 호환 주소(…/v1). 로컬 Ollama가 아니거나 실패하면 False."""
    parts = urlsplit(base_url)
    if parts.hostname not in LOCAL_HOSTS:
        return False
    root = f"{parts.scheme}://{parts.netloc}"
    body = json.dumps({"model": model, "keep_alive": 0}).encode()
    req = urllib.request.Request(  # noqa: S310 (로컬 http 주소만)
        f"{root}/api/generate", data=body, headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 (로컬 주소만)
            return bool(200 <= resp.status < 300)
    except OSError:
        return False
