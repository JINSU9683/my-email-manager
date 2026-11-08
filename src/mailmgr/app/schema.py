"""사용자 설정 표는 조립 계층에서만 쓴다."""

from mailmgr.core.store import Migration

APP_MIGRATIONS = [Migration("app", 1, "CREATE TABLE setting (key TEXT PRIMARY KEY, value TEXT NOT NULL);")]
