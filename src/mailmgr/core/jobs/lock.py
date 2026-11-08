"""작업 실행권 잠금: 데이터 폴더의 `run.lock` 파일을 잠근 프로세스만 쓰기 작업을 실행한다.

웹 서버와 작업 스케줄러 CLI가 동시에 같은 SQLite에 쓰지 않게 하려는 것이다
(docs/design-docs/module-structure-design.md의 실행 모델). 프로세스가 죽으면 OS가 잠금을 푼다.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from types import TracebackType
from typing import IO

LOCK_FILE = "run.lock"


class AlreadyRunningError(RuntimeError):
    """다른 프로세스가 실행권을 갖고 있다."""


class RunLock:
    def __init__(self, data_dir: Path) -> None:
        self.path = data_dir / LOCK_FILE
        self._fp: IO[bytes] | None = None

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fp = self.path.open("a+b")
        try:
            _lock(fp)
        except OSError as exc:
            fp.close()
            raise AlreadyRunningError(str(self.path)) from exc
        fp.seek(0)
        fp.truncate()
        fp.write(str(os.getpid()).encode())
        fp.flush()
        self._fp = fp

    def release(self) -> None:
        if self._fp is None:
            return
        try:
            _unlock(self._fp)
        finally:
            self._fp.close()
            self._fp = None

    @property
    def held(self) -> bool:
        return self._fp is not None

    def __enter__(self) -> RunLock:
        self.acquire()
        return self

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        self.release()


if sys.platform == "win32":
    import msvcrt

    def _lock(fp: IO[bytes]) -> None:
        fp.seek(0)
        msvcrt.locking(fp.fileno(), msvcrt.LK_NBLCK, 1)

    def _unlock(fp: IO[bytes]) -> None:
        fp.seek(0)
        msvcrt.locking(fp.fileno(), msvcrt.LK_UNLCK, 1)

else:  # 개발 편의(Windows 외)
    import fcntl

    def _lock(fp: IO[bytes]) -> None:
        fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _unlock(fp: IO[bytes]) -> None:
        fcntl.flock(fp.fileno(), fcntl.LOCK_UN)
