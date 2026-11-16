"""환경 변수로만 켜는 턴별 상세 기록. 일반 로그에는 내용을 쓰지 않는다."""

import json
import os
from collections.abc import Iterable, Mapping
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from threading import Lock


def enabled() -> bool:
    return os.environ.get("MAILMGR_QA_TRACE") == "1"


def directory(data_dir: Path) -> Path:
    return data_dir / "logs" / "qa-trace"


def _files(data_dir: Path, turn_id: int) -> list[Path]:
    if type(turn_id) is not int or turn_id < 1:
        raise ValueError("invalid_turn_id")
    return sorted(directory(data_dir).glob(f"????-??-??/turn-{turn_id}.jsonl"))


def read(data_dir: Path, turn_id: int) -> list[str]:
    return [
        line
        for path in _files(data_dir, turn_id)
        if path.is_file() and not path.is_symlink()
        for line in path.read_text(encoding="utf-8").splitlines()
    ]


def remove(data_dir: Path, turn_ids: Iterable[int]) -> None:
    for tid in turn_ids:
        for path in _files(data_dir, tid):
            path.unlink(missing_ok=True)


def prune(data_dir: Path, live_turn_ids: Iterable[int]) -> None:
    live = set(live_turn_ids)
    cutoff = datetime.now(UTC).date() - timedelta(days=7)
    for path in directory(data_dir).glob("????-??-??/turn-*.jsonl"):
        try:
            day = date.fromisoformat(path.parent.name)
            tid = int(path.stem.removeprefix("turn-"))
        except ValueError:
            continue
        if day < cutoff or tid not in live:
            path.unlink(missing_ok=True)


class Writer:
    def __init__(self, data_dir: Path, turn_id: int) -> None:
        self.data_dir, self.turn_id = data_dir, turn_id
        self.lock = Lock()

    def write(self, value: Mapping[str, object]) -> None:
        if not enabled():
            return
        path = directory(self.data_dir) / datetime.now(UTC).date().isoformat() / f"turn-{self.turn_id}.jsonl"
        line = json.dumps(dict(at=datetime.now(UTC).isoformat(), **value), ensure_ascii=False)
        with self.lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as stream:
                stream.write(line + "\n")
