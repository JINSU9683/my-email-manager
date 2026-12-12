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
            # 질문 실패: 턴 번호와 예외 종류·위치만, 메시지는 없음(features/qa/runner.py)
            "turn_id",
            "exception_type",
            "causes",
            "stack_summary",
            "detail",  # 실패 이유 코드(예: 근거 확인 실패의 connection), 메시지 없음
            "threads",  # 루프가 멈춘 동안 일하던 스레드의 코드 위치(app/loop_watch.py)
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
