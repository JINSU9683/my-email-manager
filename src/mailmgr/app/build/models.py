"""임베딩 후보와 별도 다운로드 스레드. 모델 파일만 Hugging Face 캐시에 받는다."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

from huggingface_hub import snapshot_download
from huggingface_hub.utils.tqdm import tqdm

from mailmgr.app.build.env import gpu_info

CATALOG = (
    ("KURE-v3(기본)", "nlpai-lab/KURE-v3", "1.1B", 3, "0.8027", "Apache-2.0(상위 모델 OpenMDW-1.1)"),
    ("KURE-v1", "nlpai-lab/KURE-v1", "568M", 2, "0.7616", "MIT"),
    (
        "arctic-ko",
        "dragonkue/snowflake-arctic-embed-l-v2.0-ko",
        "568M",
        2,
        "모델 카드에 같은 기준 없음",
        "Apache-2.0",
    ),
    ("Qwen3-Embedding-4B", "Qwen/Qwen3-Embedding-4B", "4B", 10, "모델 카드에 같은 기준 없음", "Apache-2.0"),
)


def candidates() -> list[dict[str, Any]]:
    vram = max((int(g["vram_bytes"]) for g in gpu_info()), default=0)
    return [
        {
            "name": name,
            "model": model,
            "size": size,
            "vram_gb": need,
            "score": score,
            "license": license_,
            "dimension": 1024,
            "available": vram >= need * 1024**3,
            "speed": "KURE-v3 실측 약 18.8통/초(3070 Ti, 1,024토큰)"
            if model == "nlpai-lab/KURE-v3"
            else "미측정",
        }
        for name, model, size, need, score, license_ in CATALOG
    ]


def local_model(path: Path) -> bool:
    try:
        modules = json.loads((path / "modules.json").read_text(encoding="utf-8"))
        config = json.loads((path / "config_sentence_transformers.json").read_text(encoding="utf-8"))
        return isinstance(modules, list) and isinstance(config, dict)
    except (OSError, ValueError):
        return False


def validate_model(model: str) -> str:
    for item in candidates():
        if item["model"] == model:
            if not item["available"]:
                raise ValueError("필요 VRAM보다 GPU 메모리가 부족합니다")
            return model
    path = Path(model).expanduser().resolve()
    if not local_model(path):
        raise ValueError("sentence-transformers 설정 파일이 있는 로컬 모델 폴더를 지정하세요")
    return str(path)


def cached_model(model: str) -> bool:
    if Path(model).is_dir():
        return local_model(Path(model))
    try:
        path = Path(snapshot_download(model, local_files_only=True))
        if not local_model(path):
            return False
        # 중단된 내려받기의 설정 파일만으로 준비됨을 표시하지 않는다.
        indexes = list(path.glob("*.index.json"))
        for index in indexes:
            weights = json.loads(index.read_text(encoding="utf-8")).get("weight_map", {})
            if weights and not all((path / filename).is_file() for filename in weights.values()):
                return False
        return bool(list(path.glob("*.safetensors")) or list(path.glob("pytorch_model*.bin")))
    except (OSError, ValueError):
        return False


class ModelDownloads:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._thread: threading.Thread | None = None
        self._status: dict[str, Any] = {"state": "idle", "model": None, "received_bytes": 0, "total_bytes": 0}

    def status(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._status)

    def select(self, model: str) -> dict[str, Any]:
        model = validate_model(model)
        with self._lock:
            if self._thread and self._thread.is_alive():
                if self._status["model"] != model:
                    raise ValueError("진행 중인 모델 내려받기가 끝난 뒤 다시 선택하세요")
                return dict(self._status)
            self._status = {
                "model": model,
                "state": "ready" if cached_model(model) else "downloading",
                "received_bytes": 0,
                "total_bytes": 0,
            }
            if self._status["state"] == "downloading":
                self._thread = threading.Thread(
                    target=self._download, args=(model,), name="mailmgr-model", daemon=True
                )
                self._thread.start()
            return dict(self._status)

    def _download(self, model: str) -> None:
        manager = self

        class Progress(tqdm):
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                self.byte_progress = kwargs.get("unit") == "B" and kwargs.get("desc", "").startswith(
                    "Reconstructing"
                )
                kwargs["disable"] = True
                super().__init__(*args, **kwargs)  # type: ignore[no-untyped-call]

            def update(self, n: float | None = 1) -> None:
                self.n += n or 0
                self.refresh()

            def refresh(self, *args: Any, **kwargs: Any) -> None:
                if getattr(self, "byte_progress", False):
                    with manager._lock:
                        manager._status.update(received_bytes=int(self.n), total_bytes=int(self.total or 0))

        try:
            snapshot_download(model, tqdm_class=Progress)
            with self._lock:
                self._status["state"] = "ready" if cached_model(model) else "failed"
        except Exception:
            with self._lock:
                self._status.update(
                    state="failed", error="모델을 내려받지 못했습니다. 연결과 캐시 폴더를 확인하세요."
                )
