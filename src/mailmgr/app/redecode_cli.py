"""저장된 원본 속성을 다시 읽는 관리 명령."""

import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

from mailmgr.core.jobs import AlreadyRunningError, RunLock
from mailmgr.core.store import BlobStore, Store
from mailmgr.core.store.db import BLOB_DIR, DB_FILE, connect
from mailmgr.features.ingestion.redecode import redecode
from mailmgr.features.interpretation.thread_cards import mark_cards_pending


def redecode_command(data_dir: Path, *, dry_run: bool) -> int:
    db_path, blob_dir = data_dir / DB_FILE, data_dir / BLOB_DIR
    if not db_path.is_file() or not blob_dir.is_dir():
        print("데이터베이스 또는 원본 보관소를 찾을 수 없습니다", file=sys.stderr)
        return 1
    try:
        if dry_run:
            with closing(connect(db_path, readonly=True)) as conn:
                conn.execute("BEGIN")
                result = redecode(conn, BlobStore(blob_dir), dry_run=True)
        else:
            with RunLock(data_dir), closing(Store(data_dir)) as store, store.batch() as conn:
                result = redecode(conn, store.blobs, dry_run=False)
                mark_cards_pending(conn, result.mail_ids)
        output = {
            "dry_run": dry_run,
            "rows": result.rows,
            "fields": result.fields,
            "examples": result.examples,
            "affected_mails": len(result.mail_ids),
            "unreadable": result.unreadable,
        }
        print(json.dumps(output, ensure_ascii=False, indent=2))
    except AlreadyRunningError:
        print("서버 또는 가져오기가 실행 중이라 메일 속성을 보정하지 않았습니다", file=sys.stderr)
        return 1
    except (OSError, sqlite3.Error, ValueError):
        print("저장된 메일 속성을 다시 읽는 작업을 끝내지 못했습니다", file=sys.stderr)
        return 1
    return int(bool(result.unreadable))
