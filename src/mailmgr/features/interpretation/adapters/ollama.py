"""Ollama 모델 내리기(`keep_alive: 0`). 8GB GPU에 다음 단계 모델을 올리기 위해 쓴다."""

from __future__ import annotations

import json
import socket
import urllib.request
from urllib.parse import urlsplit

LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def warm(base_url: str, model: str, timeout: float = 30, *, num_ctx: int | None = None) -> bool:
    """프롬프트 없이 로컬 모델만 올리고 명시적인 GPU 양보 전까지 유지한다.

    num_ctx는 실제 호출과 같게 준다. 다르면 Ollama가 첫 호출에서 모델을 다시 올린다.
    """
    parts = urlsplit(base_url)
    if parts.scheme not in {"http", "https"} or parts.hostname not in LOCAL_HOSTS:
        return False
    payload: dict[str, object] = {"model": model, "stream": False, "keep_alive": -1}
    if num_ctx is not None:
        payload["options"] = {"num_ctx": num_ctx}
    body = json.dumps(payload).encode()
    request = urllib.request.Request(  # noqa: S310 - 로컬 주소만 허용
        f"{parts.scheme}://{parts.netloc}/api/generate",
        data=body,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
            return bool(200 <= response.status < 300)
    except (OSError, ValueError):
        return False


def unload_all(base_url: str, timeout: float = 10) -> bool:
    """로컬 Ollama에 올라 있는 모델 전부를 조회한 뒤 기존 내리기를 재사용한다."""
    parts = urlsplit(base_url)
    if parts.hostname not in LOCAL_HOSTS:
        return False
    root = f"{parts.scheme}://{parts.netloc}"
    try:
        with urllib.request.urlopen(f"{root}/api/ps", timeout=timeout) as resp:  # noqa: S310
            models = json.load(resp)["models"]
        # 하나가 실패해도 나머지 모델을 모두 내리기를 시도한다.
        results = [unload(base_url, model["name"], timeout) for model in models]
        return all(results)
    except (OSError, ValueError, KeyError, TypeError):
        return False


def is_off(base_url: str, timeout: float = 3) -> bool:
    """로컬 Ollama 주소에 연결이 거절되는지 본다. 여러 모델을 내리기 전에 한 번만 묻는 데 쓴다.

    꺼진 주소는 요청마다 2초쯤 기다린 뒤 거절된다. 바빠서 늦는 것은 꺼진 것으로 보지 않는다.
    """
    parts = urlsplit(base_url)
    if parts.hostname not in LOCAL_HOSTS:
        return False
    try:
        with socket.create_connection((parts.hostname, parts.port or 80), timeout=timeout):
            return False
    except ConnectionRefusedError:
        return True
    except (OSError, ValueError):
        return False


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
