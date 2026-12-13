"""질문 턴의 상세 기록(형식 v2). 일반 로그에는 내용을 쓰지 않는다.

질문마다 답을 낸 과정(모델·도구 호출, 서브 에이전트 단계, 제출 뒤 처리, 오류)을 데이터 폴더 안의
JSON Lines 파일에 시간순으로 쓴다. 기본으로 켜고 설정(`qa.trace.enabled`)으로 끄며, 환경 변수
`MAILMGR_QA_TRACE`(`1`·`0`·`failed`)가 설정보다 앞선다. 형식은 agent-qa-design.md의
"턴 상세 기록과 실패 코드"를 따른다.
"""

import json
import logging
import os
import re
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from threading import Lock
from time import monotonic
from typing import Any, Literal
from uuid import uuid4

_logger = logging.getLogger(__name__)
VERSION = 2
ENV = "MAILMGR_QA_TRACE"
RETENTION_DAYS = 7
MAX_TOTAL_BYTES = 500 * 1024 * 1024
MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_FIELD_CHARS = 200_000
LARGE_FIELDS = ("input", "output", "raw", "result", "traceback")
_DAY = "????-??-??"

type Mode = Literal["on", "off", "failed"]

# 연결 비밀처럼 보이는 글자와 칸. 쓰기 직전에 가린다(설정 자격 값은 따로 받아 같은 글자를 가린다).
_SECRET_TEXT = re.compile(
    r"(?i)(?<![A-Za-z0-9])(?:bearer\s+[A-Za-z0-9._~+/=-]{8,}"
    r"|(?:sk|nvapi|xai|gsk|pplx|sk-ant)[-_][A-Za-z0-9_-]{8,}|AIza[A-Za-z0-9_-]{16,})"
)
_SECRET_KEYS = frozenset(
    {"authorization", "api_key", "apikey", "x-api-key", "headers", "password", "secret", "access_token"}
)


def env_mode() -> Mode | None:
    value = os.environ.get(ENV)
    if value is None:
        return None
    modes: dict[str, Mode] = {"1": "on", "0": "off", "failed": "failed"}
    return modes.get(value.strip().lower())


def mode(setting_enabled: bool) -> Mode:
    env = env_mode()
    if env is not None:
        return env
    return "on" if setting_enabled else "off"


def directory(data_dir: Path) -> Path:
    return data_dir / "logs" / "qa-trace"


def status(data_dir: Path, setting_enabled: bool) -> dict[str, Any]:
    env = env_mode()
    current = mode(setting_enabled)
    return dict(
        enabled=current != "off",
        mode=current,
        source="env" if env is not None else "setting",
        directory=str(directory(data_dir)),
        retention_days=RETENTION_DAYS,
        max_total_mb=MAX_TOTAL_BYTES // (1024 * 1024),
    )


def _today() -> str:
    return datetime.now(UTC).date().isoformat()


def turn_path(data_dir: Path, turn_id: int) -> Path:
    return directory(data_dir) / _today() / f"turn-{turn_id}.jsonl"


def eval_path(data_dir: Path, key: str) -> Path:
    """답변 평가 문항의 기록. 저장된 턴이 없어 문항 ID와 임의 꼬리로 이름을 짓는다."""
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", key)[:80] or "q"
    return directory(data_dir) / "eval" / _today() / f"{safe}-{uuid4().hex[:8]}.jsonl"


def _files(data_dir: Path, turn_id: int) -> list[Path]:
    if type(turn_id) is not int or turn_id < 1:
        raise ValueError("invalid_turn_id")
    return [
        path
        for path in sorted(directory(data_dir).glob(f"{_DAY}/turn-{turn_id}.jsonl"))
        if path.is_file() and not path.is_symlink()
    ]


def _lines(paths: Iterable[Path]) -> Iterator[str]:
    for path in paths:
        with path.open(encoding="utf-8") as stream:
            for line in stream:
                if line := line.rstrip("\n"):
                    yield line


def read(data_dir: Path, turn_id: int) -> list[str]:
    """v1 호환: 줄 글 그대로."""
    return list(_lines(_files(data_dir, turn_id)))


def remove(data_dir: Path, turn_ids: Iterable[int]) -> None:
    for tid in turn_ids:
        for path in _files(data_dir, tid):
            path.unlink(missing_ok=True)


def prune(data_dir: Path, live_turn_ids: Iterable[int], *, max_total: int = MAX_TOTAL_BYTES) -> int:
    """7일 지난 파일, 턴이 없는 파일을 지우고, 전체가 상한을 넘으면 오래된 날짜부터 지운다.

    남은 파일 크기의 합을 돌려준다.
    """
    live = set(live_turn_ids)
    cutoff = datetime.now(UTC).date() - timedelta(days=RETENTION_DAYS)
    root = directory(data_dir)
    kept: list[tuple[str, float, Path, int]] = []
    for path in [*root.glob(f"{_DAY}/turn-*.jsonl"), *root.glob(f"eval/{_DAY}/*.jsonl")]:
        try:
            day = date.fromisoformat(path.parent.name)
            tid = None if path.parent.parent.name == "eval" else int(path.stem.removeprefix("turn-"))
            stat = path.stat()
        except (ValueError, OSError):
            continue
        if day < cutoff or (tid is not None and tid not in live):
            path.unlink(missing_ok=True)
        else:
            kept.append((path.parent.name, stat.st_mtime, path, stat.st_size))
    total = sum(size for *_, size in kept)
    for _, _, path, size in sorted(kept, key=lambda item: (item[0], item[1])):
        if total <= max_total:
            break
        path.unlink(missing_ok=True)
        total -= size
    return total


def _shorten(text: str, path: str, truncated: dict[str, int]) -> str:
    if len(text) <= MAX_FIELD_CHARS:
        return text
    truncated[path] = len(text)
    half = MAX_FIELD_CHARS // 2
    return f"{text[:half]}\n…(가운데 {len(text) - MAX_FIELD_CHARS}자 생략)…\n{text[-half:]}"


def scrub(
    value: Any, secrets: Sequence[str] = (), *, path: str = "", truncated: dict[str, int] | None = None
) -> Any:
    """연결 비밀을 가리고 긴 글을 자른다. truncated에 자른 칸과 원래 글자 수를 모은다."""
    cut = truncated if truncated is not None else {}
    if isinstance(value, str):
        for secret in secrets:
            if len(secret) >= 6:
                value = value.replace(secret, "***")
        return _shorten(_SECRET_TEXT.sub("***", value), path, cut)
    if isinstance(value, Mapping):
        return {
            str(k): "***"
            if str(k).casefold() in _SECRET_KEYS
            else scrub(v, secrets, path=f"{path}.{k}" if path else str(k), truncated=cut)
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [scrub(v, secrets, path=f"{path}[{i}]", truncated=cut) for i, v in enumerate(value)]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return scrub(str(value), secrets, path=path, truncated=cut)


def _chars(value: Any) -> int:
    return len(value) if isinstance(value, str) else len(json.dumps(value, ensure_ascii=False))


def _same_prefix(previous: Sequence[str], current: Sequence[str]) -> int:
    count = 0
    for old, new in zip(previous, current, strict=False):
        if old != new:
            break
        count += 1
    return count


class Recorder:
    """한 턴의 기록 쓰기와 실패 진단. 기록이 꺼져 있어도 진단(마지막 성공·실패·끝나지 않은 호출)은 센다.

    쓰기는 질문 실행 스레드(와 그 서브 에이전트 스레드)에서만 하고 줄마다 파일을 닫아 내보낸다.
    """

    def __init__(
        self,
        path: Path | None,
        trace_mode: Mode,
        *,
        secrets: Sequence[str] = (),
        clock: Callable[[], float] = monotonic,
        max_file_bytes: int = MAX_FILE_BYTES,
    ) -> None:
        self.path = path if trace_mode != "off" else None
        self.mode = trace_mode
        self.secrets = tuple(s for s in secrets if s)
        self.clock, self.started = clock, clock()
        self.max_file_bytes = max_file_bytes
        self.lock = Lock()
        self.seq = 0
        self.size = 0
        self.truncated = False
        self.finished = False
        self.write_failed = False
        self.last_ok_span: str | None = None
        self.failed: tuple[str, str | None, BaseException | None] | None = None
        self.open: dict[str, tuple[str, str | None]] = {}
        self._messages: dict[str, tuple[str, list[str]]] = {}
        self._x = 0

    @property
    def writing(self) -> bool:
        return self.path is not None

    def check_span(self) -> str:
        """제출 뒤 처리(x:n) span 번호를 새로 낸다."""
        with self.lock:
            self._x += 1
            return f"x:{self._x}"

    def record(self, value: Mapping[str, Any]) -> None:
        entry = dict(value)
        exception = entry.pop("_exception", None)
        span = entry.get("span")
        kind = entry.get("kind")
        phase = entry.get("phase")
        with self.lock:
            if isinstance(span, str) and kind in {"model", "tool", "step", "check"}:
                if phase == "start":
                    self.open[span] = (str(kind), entry.get("stage") or entry.get("name"))
                elif phase == "end":
                    self.open.pop(span, None)
                    if entry.get("status") == "failed" and kind == "model":
                        self.failed = (span, entry.get("stage"), exception)
                    elif entry.get("status") in {"done", "repeated", "cut"} and kind in {
                        "model",
                        "tool",
                        "step",
                    }:
                        self.last_ok_span = span
            if self.path is None or self.finished:
                return
            if kind == "model" and phase == "end" and isinstance(span, str):
                self._dedupe(entry, str(entry.get("stage") or ""), span)
            self._write(entry)

    def _dedupe(self, entry: dict[str, Any], stage: str, span: str) -> None:
        source = entry.get("input")
        if not isinstance(source, dict):
            return
        messages = source.get("messages")
        if not isinstance(messages, list) or not stage:
            return
        encoded = [json.dumps(m, ensure_ascii=False, sort_keys=True) for m in messages]
        previous = self._messages.get(stage)
        if self.size < self.max_file_bytes:
            self._messages[stage] = (span, encoded)
        if previous is None:
            return
        count = _same_prefix(previous[1], encoded)
        if count:
            entry["input"] = {
                **source,
                "messages": [{"same_as": previous[0], "count": count}, *messages[count:]],
            }

    def _write(self, entry: dict[str, Any]) -> None:
        """기록 쓰기는 질문을 멈추지 않는다. 실패하면 이 턴의 기록만 멈추고 로그에 종류만 남긴다."""
        if self.path is None:
            return
        try:
            self._write_line(entry)
        except Exception as exc:  # 디스크·직렬화 어떤 실패도 질문 실행으로 번지지 않게 한다
            _logger.warning("qa_trace_write_failed exception=%s", type(exc).__name__)
            self.path = None
            self.write_failed = True

    def _write_line(self, entry: dict[str, Any]) -> None:
        assert self.path is not None  # noqa: S101 - _write가 확인했다
        if self.seq and not self.path.exists():
            # 질문 대화를 지우며 기록을 지웠다. 늦게 끝난 호출이 파일을 다시 만들지 않게 멈춘다.
            self.path = None
            return
        self.seq += 1
        now = datetime.now(UTC).isoformat()
        cut: dict[str, int] = {}
        body = scrub(entry, self.secrets, truncated=cut)
        if self.size >= self.max_file_bytes and body.get("kind") != "end":
            for name in LARGE_FIELDS:
                if name in body:
                    body[name] = {"omitted": _chars(body[name])}
            self.truncated = True
            self._messages.clear()
        if cut:
            body["truncated"] = cut
            self.truncated = True
        line = json.dumps(
            dict(v=VERSION, seq=self.seq, at=now, t=round(self.clock() - self.started, 3), **body),
            ensure_ascii=False,
            default=str,
        )
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as stream:
            stream.write(line + "\n")
        self.size += len(line.encode("utf-8")) + 1

    def context(self) -> tuple[str | None, str | None, BaseException | None]:
        """실패 위치: (단계, span, 그 호출의 예외). 실패한 모델 호출, 없으면 끝나지 않은 호출."""
        with self.lock:
            if self.open:
                span, (kind, name) = next(reversed(self.open.items()))
                if self.failed is None or kind == "model":
                    return (name if kind == "model" else None), span, None
            if self.failed is not None:
                span, stage, exception = self.failed
                return stage, span, exception
            return None, None, None

    def finish(self, entry: Mapping[str, Any], *, failed: bool) -> Path | None:
        """끝 줄을 쓴다. 실패만 남기는 모드에서 실패하지 않은 턴은 파일을 지운다."""
        with self.lock:
            if self.finished:
                return self.path if self.path is not None and self.path.exists() else None
            if self.path is not None:
                self._write({"kind": "end", "span": "turn", "parent": None, **entry})
            self.finished = True
            if self.path is None:
                return None
            if self.mode == "failed" and not failed:
                self.path.unlink(missing_ok=True)
                return None
            return self.path


def close_interrupted(data_dir: Path, turn_id: int) -> str | None:
    """서버가 다시 시작되어 끊긴 턴의 기록 끝에 end 줄을 덧붙인다. 마지막으로 끝난 호출을 돌려준다."""
    paths = _files(data_dir, turn_id)
    if not paths:
        return None
    last_ok: str | None = None
    seq = 0
    for line in _lines(paths):
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        seq = max(seq, int(entry.get("seq") or 0))
        if entry.get("kind") == "end" and entry.get("span") == "turn":
            return None
        if entry.get("phase") == "end" and entry.get("status") in {"done", "repeated", "cut"}:
            last_ok = entry.get("span")
    failure = dict(
        code="turn.interrupted",
        error="interrupted",
        stage=None,
        span=None,
        last_ok_span=last_ok,
        cause="서버 다시 시작",
        exception="-",
        causes="-",
        http_status=None,
        at="-",
    )
    line = json.dumps(
        dict(
            v=VERSION,
            seq=seq + 1,
            at=datetime.now(UTC).isoformat(),
            t=None,
            kind="end",
            span="turn",
            parent=None,
            status="failed",
            error="interrupted",
            failure=failure,
        ),
        ensure_ascii=False,
    )
    with paths[-1].open("a", encoding="utf-8") as stream:
        stream.write(line + "\n")
    return last_ok


def _summary(entry: dict[str, Any]) -> dict[str, Any]:
    for name in LARGE_FIELDS:
        if name in entry and not (isinstance(entry[name], dict) and "omitted" in entry[name]):
            entry[name] = {"chars": _chars(entry[name])}
    return entry


def read_index(data_dir: Path, turn_id: int) -> dict[str, Any] | None:
    """기록 목록. 큰 칸은 글자 수로 줄인다. 한 줄씩 읽어 큰 파일도 한꺼번에 올리지 않는다."""
    paths = _files(data_dir, turn_id)
    if not paths:
        return None
    records: list[dict[str, Any]] = []
    lines: list[str] = []
    version = 1
    for line in _lines(paths):
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict) and entry.get("v") == VERSION:
            version = VERSION
            records.append(_summary(entry))
        else:
            lines.append(line)
    if version == 1:
        return dict(turn_id=turn_id, version=1, lines=lines)
    end = next((r for r in reversed(records) if r.get("kind") == "end"), None)
    return dict(
        turn_id=turn_id,
        version=VERSION,
        status=end.get("status") if end else "running",
        failure=end.get("failure") if end else None,
        truncated=any(
            "truncated" in r or any(isinstance(r.get(n), dict) and "omitted" in r[n] for n in LARGE_FIELDS)
            for r in records
        ),
        records=records,
    )


def read_span(data_dir: Path, turn_id: int, span: str) -> dict[str, Any] | None:
    """한 span의 줄 전부. input.messages의 same_as를 앞 호출의 메시지로 이어 붙여 전체로 돌려준다."""
    paths = _files(data_dir, turn_id)
    if not paths:
        return None
    records: list[dict[str, Any]] = []
    messages: dict[str, list[Any]] = {}
    for line in _lines(paths):
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict) or entry.get("v") != VERSION:
            continue
        source = entry.get("input")
        if (
            entry.get("kind") == "model"
            and entry.get("phase") == "end"
            and isinstance(source, dict)
            and isinstance(found := source.get("messages"), list)
        ):
            messages[str(entry.get("span"))] = found
        if entry.get("span") == span:
            records.append(entry)
    if not records:
        return {"turn_id": turn_id, "span": span, "records": []}

    def restore(items: list[Any], depth: int = 0) -> list[Any]:
        if not items or depth > 50:
            return items
        head = items[0]
        if isinstance(head, dict) and set(head) == {"same_as", "count"}:
            base = restore(messages.get(str(head["same_as"]), []), depth + 1)
            return [*base[: int(head["count"])], *items[1:]]
        return items

    for entry in records:
        source = entry.get("input")
        if isinstance(source, dict) and isinstance(source.get("messages"), list):
            entry["input"] = {**source, "messages": restore(source["messages"])}
    return {"turn_id": turn_id, "span": span, "records": records}
