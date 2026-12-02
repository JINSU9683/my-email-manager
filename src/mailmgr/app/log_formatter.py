"""서버·모델 자식이 함께 쓰는 민감한 문자열 없는 JSON 사건 형식."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any


class SafeFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        value: dict[str, Any] = {
            "time": self.formatTime(record),
            "level": record.levelname,
            "logger": record.name,
            "event": getattr(record, "safe_event", "log"),
        }
        for name in (
            "route",
            "method",
            "status",
            "seconds",
            "job_id",
            "build_id",
            "category",
            "attempt",
            "waited_seconds",
            "http_429_count",
            "timing",  # 숫자만 담은 정규화 시간 요약(features/ingestion/timing.py)
        ):
            if hasattr(record, name):
                value[name] = getattr(record, name)
        if record.exc_info and record.exc_info[0]:
            value["exception"] = record.exc_info[0].__name__
            frames = []
            tb = record.exc_info[2]
            while tb:
                frames.append(
                    {
                        "file": Path(tb.tb_frame.f_code.co_filename).name,
                        "function": tb.tb_frame.f_code.co_name,
                        "line": tb.tb_lineno,
                    }
                )
                tb = tb.tb_next
            value["stack"] = frames
        return json.dumps(value, ensure_ascii=False)
