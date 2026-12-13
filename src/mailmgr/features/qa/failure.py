"""질문 실패의 원인 코드. 턴 `error`(화면 문구 열쇠)보다 자세한 `failure.code`를 정한다.

코드는 고정 목록이고 예외 클래스 이름은 코드에 넣지 않는다(`exception` 칸에만). 원인 문구(`cause`)는
HTTP 상태·예외 종류·게이트웨이가 정한 형식 오류 문구뿐이며 질문·메일 글과 예외 메시지는 넣지 않는다.
"""

from collections.abc import Iterator
from dataclasses import asdict, dataclass
from typing import Any

from mailmgr.core.llm.gateway import BudgetExhausted, ContextOverflow, InvalidResponse, LlmUnavailable
from mailmgr.core.llm.rate_limit import RateLimited, http_status
from mailmgr.core.llm.tools import ToolsUnsupported
from mailmgr.features.qa.compact import ContextFull
from mailmgr.features.qa.verify import VerifyFailed

FAILURE_CODES = frozenset(
    {
        "model.connection",
        "model.http_5xx",
        "model.http_4xx",
        "model.rate_limited",
        "model.call_timeout",
        "model.invalid_response",
        "model.output_limit",
        "model.context_overflow",
        "model.tools_unsupported",
        "verify.connection",
        "verify.model_failed",
        "verify.timeout",
        "verify.too_long",
        "verify.unknown",
        "turn.time_limit",
        "turn.source_gone",
        "turn.interrupted",
        "compact.failed",
        "tool.exception",
        "internal.exception",
    }
)
# 게이트웨이가 정한 형식 오류 문구(gateway.py). 이 밖의 메시지는 원인으로 옮기지 않는다.
_SAFE_INVALID = frozenset(
    {
        "출력 한도에 도달함",
        "도구 호출 형식 오류",
        "빈 응답",
        "JSON 객체 형식 오류",
        "empty_stream",
        "incomplete_tool_stream",
    }
)
_CUT = "출력 한도에 도달함"


@dataclass(frozen=True)
class Failure:
    code: str
    error: str
    stage: str | None = None
    span: str | None = None
    last_ok_span: str | None = None
    cause: str = "-"
    exception: str = "-"
    causes: str = "-"
    http_status: int | None = None
    at: str = "-"

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def chain(exc: BaseException) -> Iterator[BaseException]:
    """예외와 감싼 원인을 바깥에서 안쪽 순서로(최대 6개)."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen and len(seen) < 6:
        seen.add(id(current))
        yield current
        current = current.__cause__ or current.__context__


def model_code(exc: BaseException) -> tuple[str, str, int | None]:
    """모델 호출 하나가 실패한 원인: (코드, 짧은 원인 문구, HTTP 상태)."""
    status = http_status(exc)
    names = [type(item).__name__ for item in chain(exc)]
    innermost = names[-1] if names else type(exc).__name__
    if isinstance(exc, (ContextOverflow, ContextFull)):
        return "model.context_overflow", "문맥 길이 초과", status
    if isinstance(exc, ToolsUnsupported):
        return "model.tools_unsupported", "도구 호출 미지원", status
    if isinstance(exc, RateLimited) or status == 429:
        return "model.rate_limited", "HTTP 429" if status == 429 else "요청 한도", status
    if isinstance(exc, BudgetExhausted):
        return "model.call_timeout", innermost, status
    if isinstance(exc, InvalidResponse):
        text = str(exc)
        if text == _CUT:
            return "model.output_limit", _CUT, status
        return "model.invalid_response", text if text in _SAFE_INVALID else type(exc).__name__, status
    if "LengthFinishReasonError" in names:
        return "model.output_limit", _CUT, status
    if isinstance(exc, (LlmUnavailable, OSError, ConnectionError)):
        if status is not None and status >= 500:
            return "model.http_5xx", f"HTTP {status}", status
        if status is not None and 400 <= status < 500:
            return "model.http_4xx", f"HTTP {status}", status
        return "model.connection", innermost, status
    if isinstance(exc, TimeoutError):
        return "model.call_timeout", "TimeoutError", status
    if status is not None:
        kind = "model.http_5xx" if status >= 500 else "model.http_4xx"
        return kind, f"HTTP {status}", status
    if isinstance(exc, ValueError):
        # 응답 형식 확인(validate)·JSON 해석 실패. pydantic ValidationError도 ValueError다.
        return "model.invalid_response", type(exc).__name__, status
    return "internal.exception", type(exc).__name__, status


_VERIFY = {
    "connection": "verify.connection",
    "model_failed": "verify.model_failed",
    "timeout": "verify.timeout",
    "too_long": "verify.too_long",
}


def classify(
    exc: BaseException,
    error: str,
    *,
    stage: str | None = None,
    span: str | None = None,
    last_ok_span: str | None = None,
    span_exception: BaseException | None = None,
    causes: str = "-",
    at: str = "-",
) -> Failure:
    """턴을 끝낸 예외의 원인. span·stage는 마지막으로 실패한(또는 끝나지 않은) 모델 호출이다.

    span_exception은 그 모델 호출에서 난 예외다. 턴 예외가 그 예외를 감쌌거나 같으면 모델 호출의
    원인(HTTP 상태 등)을 쓴다.
    """
    base: dict[str, Any] = dict(
        error=error, last_ok_span=last_ok_span, exception=type(exc).__name__, causes=causes, at=at
    )
    if error == "source_gone":
        return Failure("turn.source_gone", cause="출처 메일 없음", **base)
    if error == "interrupted":
        return Failure("turn.interrupted", cause="서버 다시 시작", **base)
    if isinstance(exc, VerifyFailed):
        inner = span_exception if span_exception is not None else exc
        status = http_status(inner)
        return Failure(
            _VERIFY.get(exc.reason, "verify.unknown"),
            stage=stage or "qa_verify",
            span=span,
            cause=exc.reason or "-",
            http_status=status,
            **base,
        )
    if isinstance(exc, TimeoutError) and str(exc) == "compact_failed":
        return Failure("compact.failed", stage=stage, span=span, cause="압축 실패", **base)
    model_failure = isinstance(
        exc, (LlmUnavailable, RateLimited, InvalidResponse, ContextOverflow, ContextFull, ToolsUnsupported)
    )
    if model_failure:
        source = exc
        if span_exception is not None and any(item is span_exception for item in chain(exc)):
            source = span_exception
        code, cause, status = model_code(source)
        return Failure(code, stage=stage, span=span, cause=cause, http_status=status, **base)
    if isinstance(exc, TimeoutError):
        # 전체 실행 시간 한도(qa_budget·timeout). 그때 돌던 호출을 span으로 남긴다.
        return Failure("turn.time_limit", stage=stage, span=span, cause="실행 시간 한도", **base)
    if span is not None and span.startswith(("t:", "s:")):
        return Failure("tool.exception", stage=stage, span=span, cause=type(exc).__name__, **base)
    return Failure("internal.exception", stage=stage, span=span, cause=type(exc).__name__, **base)
