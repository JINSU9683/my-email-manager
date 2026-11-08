"""파일/COM 접근은 요청 루프 밖에서, 연결과 COM 수명은 해당 스레드 안에서 끝낸다."""

from __future__ import annotations

from collections import defaultdict
from pathlib import Path
from typing import Any

from mailmgr.core.store import Store
from mailmgr.features.ingestion.adapters.outlook_com import ComFolder, connect_outlook
from mailmgr.features.ingestion.com_job import register_outlook
from mailmgr.features.ingestion.pst_job import register_pst


def add_psts(data_dir: Path, paths: list[str]) -> list[dict[str, Any]]:
    store = Store(data_dir)
    items: list[dict[str, Any]] = []
    try:
        for value in paths:
            try:
                path = Path(value).expanduser().resolve()
                valid = path.suffix.lower() == ".pst" and path.is_file()
            except (OSError, ValueError):
                valid = False
            if not valid:
                items.append({"path": value, "status": "error", "detail": "실제 .pst 파일 경로를 지정하세요"})
                continue
            before = {
                r[0] for r in store.writer.execute("SELECT id FROM source WHERE status!='unregistered'")
            }
            try:
                with store.batch() as conn:
                    sid = register_pst(conn, path)
                state = store.writer.execute("SELECT status FROM source WHERE id=?", (sid,)).fetchone()[0]
                items.append(
                    {
                        "path": str(path),
                        "id": sid,
                        "status": "pending_locked"
                        if state == "pending_locked"
                        else "exists"
                        if sid in before
                        else "added",
                    }
                )
            except Exception:
                items.append(
                    {
                        "path": str(path),
                        "status": "error",
                        "detail": "PST를 열 수 없습니다. 파일 상태를 확인하세요.",
                    }
                )
    finally:
        store.close()
    return items


def outlook_folders() -> list[dict[str, Any]]:
    session = connect_outlook(True)
    try:
        return session.mailbox().folder_tree()
    finally:
        session.close()


def add_outlook(data_dir: Path, values: list[dict[str, str]]) -> list[int]:
    by_store: dict[str, list[ComFolder]] = defaultdict(list)
    for value in values:
        by_store[value["store_id"]].append(ComFolder(value["entry_id"], value["store_id"], value["path"]))
    store = Store(data_dir)
    session = connect_outlook(True)
    try:
        mailbox = session.mailbox()
        # 클라이언트의 경로를 신뢰하지 않고 COM으로 실제 폴더를 확인한다.
        for folders in by_store.values():
            for n, folder in enumerate(folders):
                actual = mailbox.folder(folder.entry_id, folder.store_id)
                if int(actual.DefaultItemType) != 0:
                    raise ValueError("메일 폴더를 선택하세요")
                folders[n] = ComFolder(str(actual.EntryID), str(actual.StoreID), str(actual.FolderPath))
        with store.batch() as conn:
            return [register_outlook(conn, mailbox, folders) for folders in by_store.values()]
    finally:
        session.close()
        store.close()
