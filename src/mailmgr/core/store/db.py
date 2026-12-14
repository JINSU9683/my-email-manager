"""SQLite 연결, 트랜잭션, 마이그레이션.

- 연결은 WAL 모드이고 자동 커밋(`isolation_level=None`)으로 열어 트랜잭션을 직접 관리한다.
- 쓰기는 `Store.batch()` 하나로만 연다: 묶음의 데이터, 진행 위치, 이벤트가 같은 트랜잭션에 들어간다.
- 같은 프로세스·같은 DB의 쓰기는 공정하게 나눈다(초기 구축 설계 "쓰기 잠금 공정성"): 적재처럼 짧은 트랜잭션을
  쉬지 않고 이어 여는 `background` 저장소는 다른 쓰기가 기다리는 동안 다음 트랜잭션을 열지 않는다. SQLite의
  잠금 대기는 잠깐 자고 다시 시도하는 방식이라, 커밋 직후 바로 다시 여는 쪽에 계속 밀리기 때문이다. 다른
  프로세스(`mailmgr run` 등)와의 순서는 지금처럼 SQLite 잠금 대기에 맡긴다.
- 마이그레이션은 모듈별 이름공간(namespace)과 버전으로 기록한다. 표는 그 표를 소유한 모듈이 만든다.
"""

from __future__ import annotations

import contextvars
import logging
import os
import sqlite3
import sys
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import sqlite_vec  # type: ignore[import-untyped]

from mailmgr.core.config import ConfigStore, default_config_store
from mailmgr.core.store.blobs import BlobStore

DB_FILE = "mail.db"
BLOB_DIR = "blobs"
WRITE_WAIT_S = 5.0  # 쓰기 순서 대기 한도. 연결의 잠금 대기 시간(busy_timeout)과 같다.
# 적재 쪽 쓰기 트랜잭션이 이보다 오래 잠금을 잡으면 기록한다. 그동안 요청 쪽 쓰기는 WRITE_WAIT_S까지 기다린다.
SLOW_WRITE_S = 2.0
# 요청 쪽 쓰기가 차례를 이보다 오래 기다리면 기록한다.
SLOW_WAIT_S = 1.0

_logger = logging.getLogger(__name__)
_write_label: contextvars.ContextVar[str | None] = contextvars.ContextVar("write_label", default=None)


@contextmanager
def write_label(label: str) -> Iterator[None]:
    """이 블록에서 여는 쓰기 트랜잭션의 이름(예: 작업 종류). 느린 쓰기 기록에만 쓴다."""
    token = _write_label.set(label)
    try:
        yield
    finally:
        _write_label.reset(token)


def _caller() -> str:
    """이름이 없는 쓰기의 호출 위치(파일:함수). 메일 내용은 담지 않는다."""
    frame = sys._getframe(1)
    while frame is not None and Path(frame.f_code.co_filename).name in {"db.py", "contextlib.py"}:
        frame = frame.f_back  # type: ignore[assignment]
    if frame is None:
        return "unknown"
    return f"{Path(frame.f_code.co_filename).stem}:{frame.f_code.co_name}"


def _label() -> str:
    return _write_label.get() or _caller()


def now_utc() -> str:
    """저장용 시각: UTC ISO 8601(초 단위). DASL 필터가 UTC로 비교하는 것과 맞춘다(PoC-3)."""
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def connect(path: Path, *, readonly: bool = False) -> sqlite3.Connection:
    if readonly:
        conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, isolation_level=None)
    else:
        conn = sqlite3.connect(path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.enable_load_extension(True)
    try:
        sqlite_vec.load(conn)
    finally:
        conn.enable_load_extension(False)
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA foreign_keys = ON")
    if not readonly:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
    return conn


@dataclass(frozen=True)
class Migration:
    namespace: str  # 소유 모듈(예: "core", "ingestion")
    version: int
    sql: str
    backfill: Callable[[sqlite3.Connection], None] | None = None


@contextmanager
def savepoint(conn: sqlite3.Connection, name: str = "item") -> Iterator[None]:
    """트랜잭션 안의 작은 단위. 예외가 나면 이 단위의 쓰기만 되돌린다(실패 메일 격리)."""
    conn.execute(f"SAVEPOINT {name}")
    try:
        yield
    except BaseException:
        conn.execute(f"ROLLBACK TO {name}")
        conn.execute(f"RELEASE {name}")
        raise
    conn.execute(f"RELEASE {name}")


class _WriteGate:
    """한 DB 파일에 대한 프로세스 안 쓰기 순서."""

    def __init__(self) -> None:
        self.cond = threading.Condition()
        self.waiting = 0  # 기다리거나 트랜잭션 중인 앞 쓰기(요청 쪽 등) 수
        self.background = 0  # 열려 있거나 열리는 중인 background 트랜잭션 수


_gates: dict[str, _WriteGate] = {}
_gates_lock = threading.Lock()


def _gate(db_path: Path) -> _WriteGate:
    key = os.path.normcase(str(db_path.resolve()))
    with _gates_lock:
        return _gates.setdefault(key, _WriteGate())


class Store:
    """데이터 폴더의 SQLite 파일 하나. 원본 파일 보관소는 mail.db에서 쓴다.

    `background=True`는 적재 스레드처럼 쓰기 트랜잭션을 이어 여는 쪽이다. 같은 프로세스의 다른 저장소가
    쓰기를 기다리거나 쓰는 동안에는 다음 트랜잭션을 열지 않고 양보한다(최대 `WRITE_WAIT_S`).
    """

    def __init__(
        self,
        data_dir: Path,
        *,
        db_file: str = DB_FILE,
        config: ConfigStore | None = None,
        background: bool = False,
    ) -> None:
        self.config = config or default_config_store()
        self.data_dir = data_dir
        data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = data_dir / db_file
        if db_file == DB_FILE:
            self.blobs = BlobStore(data_dir / BLOB_DIR)
        self.background = background
        self._gate = _gate(self.db_path)
        self._writer: sqlite3.Connection | None = None
        self._close_callbacks: list[Callable[[], None]] = []
        self._commit_callbacks: list[Callable[[sqlite3.Connection], None]] = []

    @property
    def writer(self) -> sqlite3.Connection:
        """쓰기 연결(작업 실행권을 가진 프로세스의 한 스레드만 쓴다)."""
        if self._writer is None:
            self._writer = connect(self.db_path)
        return self._writer

    def reader(self) -> sqlite3.Connection:
        """읽기 전용 연결. 웹 요청 처리처럼 쓰기 작업과 동시에 읽을 때 쓴다."""
        self.writer  # noqa: B018 - DB 파일이 없으면 먼저 만든다
        return connect(self.db_path, readonly=True)

    @contextmanager
    def batch(self) -> Iterator[sqlite3.Connection]:
        """쓰기 트랜잭션 하나. 블록이 예외 없이 끝나면 커밋하고, 예외가 나면 모두 되돌린다.

        앞 쓰기는 같은 프로세스의 background 트랜잭션이 끝나기를 기다린 뒤 연다. 그 사이 background는
        새 트랜잭션을 열지 않으므로 잠금이 앞 쓰기로 바로 넘어간다. 기다림이 `WRITE_WAIT_S`를 넘으면
        SQLite 잠금 대기 시간 초과와 같은 `sqlite3.OperationalError`를 낸다.
        """
        gate = self._gate
        if self.background:
            with gate.cond:
                # 앞 쓰기가 끝없이 이어져도 적재가 멈추지 않게 기다림에 한도를 둔다(그 뒤는 SQLite 순서).
                gate.cond.wait_for(lambda: gate.waiting == 0, timeout=WRITE_WAIT_S)
                gate.background += 1
        else:
            started = time.monotonic()
            with gate.cond:
                gate.waiting += 1
                ready = gate.cond.wait_for(lambda: gate.background == 0, timeout=WRITE_WAIT_S)
            waited = time.monotonic() - started
            if waited >= SLOW_WAIT_S or not ready:
                # 어느 요청 쪽 쓰기가 적재의 긴 트랜잭션 뒤에서 얼마나 기다렸는지 남긴다.
                _logger.warning(
                    "",
                    extra={
                        "safe_event": "write_wait",
                        "category": _label(),
                        "waited_seconds": round(waited, 2),
                        "detail": "ok" if ready else "timeout",
                    },
                )
            if not ready:
                self._leave()
                raise sqlite3.OperationalError("database is locked")
        held_from = None
        outcome = "rollback"
        try:
            conn = self.writer
            conn.execute("BEGIN IMMEDIATE")
            held_from = time.monotonic()
            try:
                yield conn
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")
            outcome = "commit"
        finally:
            self._leave()
            if held_from is not None and self.background:
                held = time.monotonic() - held_from
                if held >= SLOW_WRITE_S:
                    # 이 시간 동안 같은 프로세스의 요청 쪽 쓰기(판단 응답 등)는 기다린다.
                    _logger.warning(
                        "",
                        extra={
                            "safe_event": "slow_write",
                            "category": _label(),
                            "seconds": round(held, 2),
                            "detail": outcome,
                        },
                    )
        for callback in self._commit_callbacks:
            callback(conn)

    def _leave(self) -> None:
        gate = self._gate
        with gate.cond:
            if self.background:
                gate.background -= 1
            else:
                gate.waiting -= 1
            gate.cond.notify_all()

    def migrate(self, migrations: Sequence[Migration]) -> list[tuple[str, int]]:
        """core를 먼저, 나머지는 이름공간·버전 순으로 적용하고 적용한 목록을 돌려준다."""
        conn = self.writer
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migration ("
            " namespace TEXT NOT NULL, version INTEGER NOT NULL, applied_at TEXT NOT NULL,"
            " PRIMARY KEY (namespace, version))"
        )
        done = {(r["namespace"], r["version"]) for r in conn.execute("SELECT * FROM schema_migration")}
        applied: list[tuple[str, int]] = []
        # FK·뷰가 있는 기능 표를 재구성할 때도 참조 대상 표가 먼저 존재해야 한다(core 먼저, 그다음 호출 순서).
        ns_order = {ns: i for i, ns in enumerate(dict.fromkeys(m.namespace for m in migrations))}
        for m in sorted(migrations, key=lambda m: (m.namespace != "core", ns_order[m.namespace], m.version)):
            if (m.namespace, m.version) in done:
                continue
            with self.batch() as tx:
                if tx.execute(
                    "SELECT 1 FROM schema_migration WHERE namespace=? AND version=?",
                    (m.namespace, m.version),
                ).fetchone():
                    continue
                for statement in _split_sql(m.sql):
                    tx.execute(statement)
                if m.backfill is not None:
                    m.backfill(tx)
                tx.execute(
                    "INSERT INTO schema_migration VALUES (?, ?, ?)", (m.namespace, m.version, now_utc())
                )
            applied.append((m.namespace, m.version))
        return applied

    def on_close(self, callback: Callable[[], None]) -> None:
        """이 저장소 수명에 조립한 외부 자원을 연결한다. core는 자원의 구현을 알지 않는다."""
        self._close_callbacks.append(callback)

    def on_commit(self, callback: Callable[[sqlite3.Connection], None]) -> None:
        """묶음이 커밋되고 쓰기 순서를 양보한 뒤 부른다."""
        self._commit_callbacks.append(callback)

    def close(self) -> None:
        self._commit_callbacks.clear()
        callbacks, self._close_callbacks = self._close_callbacks, []
        for callback in reversed(callbacks):
            callback()
        if self._writer is not None:
            self._writer.close()
            self._writer = None


def _split_sql(script: str) -> list[str]:
    """마이그레이션 SQL을 문장 단위로 나눈다(`executescript`는 열린 트랜잭션을 커밋해 버린다)."""
    statements: list[str] = []
    buffer = ""
    for line in script.splitlines(keepends=True):
        buffer += line
        if sqlite3.complete_statement(buffer):
            if buffer.strip():
                statements.append(buffer.strip())
            buffer = ""
    if buffer.strip():
        raise ValueError(f"끝나지 않은 SQL 문장: {buffer.strip()[:60]}")
    return statements
