"""원문은 화면에만 출력하며 서버의 파일 로그 설정을 불러오지 않는다."""

import json
import sys
from pathlib import Path

from mailmgr.core.jobs import AlreadyRunningError, RunLock
from mailmgr.core.store import BlobStore, Store
from mailmgr.core.store.db import connect
from mailmgr.features.ingestion.restored import repair_restored_subjects, restored_details


def restored_command(data_dir: Path, mail_id: int | None = None) -> int:
    if not (data_dir / "mail.db").is_file():
        print("데이터베이스를 찾을 수 없습니다", file=sys.stderr)
        return 1
    try:
        if mail_id is not None:
            conn = connect(data_dir / "mail.db", readonly=True)
            try:
                print(
                    json.dumps(
                        restored_details(conn, BlobStore(data_dir / "blobs"), mail_id),
                        ensure_ascii=False,
                        indent=2,
                        default=str,
                    )
                )
            finally:
                conn.close()
        else:
            with RunLock(data_dir):
                store = Store(data_dir)
                try:
                    with store.batch() as conn:
                        result = repair_restored_subjects(conn, store.blobs)
                    print(json.dumps(result, ensure_ascii=False))
                finally:
                    store.close()
    except AlreadyRunningError:
        print("서버 또는 가져오기가 실행 중이라 제목을 보정하지 않았습니다", file=sys.stderr)
        return 1
    except (OSError, ValueError):
        print("복원 메일 또는 원본을 읽을 수 없습니다", file=sys.stderr)
        return 1
    return 0
