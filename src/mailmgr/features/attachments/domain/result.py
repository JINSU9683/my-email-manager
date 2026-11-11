"""문서 읽기 포트와 추출 작업이 공유하는 결과."""

from dataclasses import dataclass


@dataclass
class Extracted:
    status: str
    text: str
    extractor: str
    detected_type: str = "unknown"
    failure_reason: str | None = None
