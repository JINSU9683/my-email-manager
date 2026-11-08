"""메일 저장소: SQLite 연결·마이그레이션, 원본 파일 보관소."""

from mailmgr.core.store.blobs import BlobStore
from mailmgr.core.store.db import Migration, Store, connect, now_utc, savepoint
from mailmgr.core.store.schema import CORE_MIGRATIONS

__all__ = ["CORE_MIGRATIONS", "BlobStore", "Migration", "Store", "connect", "now_utc", "savepoint"]
