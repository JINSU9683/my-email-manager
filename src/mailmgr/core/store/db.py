"""SQLite 연결, 트랜잭션, 마이그레이션.

- 연결은 WAL 모드이고 자동 커밋(`isolation_level=None`)으로 열어 트랜잭션을 직접 관리한다.
- 쓰기는 `Store.batch()` 하나로만 연다: 묶음의 데이터, 진행 위치, 이벤트가 같은 트랜잭션에 들어간다.
- 마이그레이션은 모듈별 이름공간(namespace)과 버전으로 기록한다. 표는 그 표를 소유한 모듈이 만든다.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import sqlite_vec  # type: ignore[import-untyped]

from mailmgr.core.config import ConfigStore, default_config_store
from mailmgr.core.store.blobs import BlobStore

DB_FILE = "mail.db"
BLOB_DIR = "blobs"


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


class Store:
    """메일 저장소: 데이터 폴더의 `mail.db`와 원본 파일 보관소."""

    def __init__(self, data_dir: Path, *, config: ConfigStore | None = None) -> None:
        self.config = config or default_config_store()
        self.data_dir = data_dir
        data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = data_dir / DB_FILE
        self.blobs = BlobStore(data_dir / BLOB_DIR)
        self._writer: sqlite3.Connection | None = None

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
        """쓰기 트랜잭션 하나. 블록이 예외 없이 끝나면 커밋하고, 예외가 나면 모두 되돌린다."""
        conn = self.writer
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")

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
        # FK가 있는 기능 표를 재구성할 때도 참조 대상 작업 표가 먼저 존재해야 한다.
        for m in sorted(migrations, key=lambda m: (m.namespace != "core", m.namespace, m.version)):
            if (m.namespace, m.version) in done:
                continue
            with self.batch() as tx:
                for statement in _split_sql(m.sql):
                    tx.execute(statement)
                tx.execute(
                    "INSERT INTO schema_migration VALUES (?, ?, ?)", (m.namespace, m.version, now_utc())
                )
            applied.append((m.namespace, m.version))
        return applied

    def close(self) -> None:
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
