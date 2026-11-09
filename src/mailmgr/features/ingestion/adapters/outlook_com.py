"""Outlook COM 어댑터: 목록은 `Folder.GetTable`(열 6개), 원본은 `SaveAs(.msg)`(수집 설계 문서 "COM 어댑터").

- 목록에는 본문을 읽지 않는다. 식별자·수정 시각·받은 시각·범주만 받는다.
- 증분 필터의 시각은 UTC로 넣는다. 현지 시각을 넣으면 9시간 어긋난다(PoC-3).
- `.msg`는 임시 폴더에 저장해 읽은 뒤 바로 지운다.
"""

from __future__ import annotations

import tempfile
from collections.abc import Iterator
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any

from mailmgr.core.outlook import OutlookSession, com_retry
from mailmgr.features.ingestion.adapters.msg_file import parse_msg
from mailmgr.features.ingestion.capture import Captured, CopyRef

PT = "http://schemas.microsoft.com/mapi/proptag/"
COL_SEARCH_KEY = PT + "0x300B0102"
COL_MESSAGE_ID = PT + "0x1035001F"
COL_LAST_MOD = PT + "0x30080040"
# ReceivedTime과 같은 속성. Table의 namespace 시각은 UTC이며 내장 이름은 현지 시각이다.
# https://learn.microsoft.com/en-us/office/client-developer/outlook/pia/
# how-to-filter-and-display-multivalued-properties-when-enumerating-items-in-a-folder
COL_RECEIVED = PT + "0x0E060040"
COL_CATEGORIES = "Categories"  # 내장 이름으로 받으면 쉼표로 구분한 문자열이다.
OL_USER_ITEMS = 0
OL_MSG_UNICODE = 9
OL_FOLDER_INBOX = 6
OL_FOLDER_SENT = 5


@dataclass(frozen=True)
class ComFolder:
    entry_id: str
    store_id: str
    path: str


def _iso(value: Any) -> str | None:
    """GetTable의 MAPI 속성 열 시각(UTC로 온다)을 저장 형식으로."""
    if value is None:
        return None
    dt = datetime(value.year, value.month, value.day, value.hour, value.minute, value.second, tzinfo=UTC)
    return dt.isoformat().replace("+00:00", "Z")


class OutlookMailbox:
    def __init__(self, session: OutlookSession) -> None:
        self.ns = session.namespace

    def store_info(self, folder: ComFolder) -> tuple[str, str]:
        """폴더가 있는 스토어의 (StoreID, 표시 이름)."""
        for store in self.ns.Stores:
            if str(store.StoreID) == folder.store_id:
                return str(store.StoreID), str(store.DisplayName)
        return folder.store_id, folder.path.strip("\\").split("\\")[0]

    def default_folders(self) -> list[ComFolder]:
        """초기 구축 기본 감시 폴더: 받은 편지함과 보낸 편지함."""
        out = []
        for kind in (OL_FOLDER_INBOX, OL_FOLDER_SENT):
            f = com_retry(partial(self.ns.GetDefaultFolder, kind))
            out.append(ComFolder(str(f.EntryID), str(f.StoreID), str(f.FolderPath)))
        return out

    def folder_tree(self) -> list[dict[str, Any]]:
        """폴더 메타데이터만 읽는다. 항목 본문과 첨부에는 접근하지 않는다."""
        result: list[dict[str, Any]] = []

        def walk(folder: Any, store_id: str, depth: int, defaults: set[str], pst: bool) -> None:
            entry_id = str(folder.EntryID)
            result.append(
                {
                    "entry_id": entry_id,
                    "store_id": store_id,
                    "name": str(folder.Name),
                    "path": str(folder.FolderPath),
                    "count": int(com_retry(lambda: folder.Items.Count)),
                    "depth": depth,
                    "default": entry_id in defaults,
                    "selectable": int(folder.DefaultItemType) == 0,
                    "pst": pst,
                }
            )
            for child in folder.Folders:
                walk(child, store_id, depth + 1, defaults, pst)

        for store in self.ns.Stores:
            defaults: set[str] = set()
            for kind in (OL_FOLDER_INBOX, OL_FOLDER_SENT):
                # 기본 폴더가 없는 보관 스토어도 표시한다.
                with suppress(Exception):
                    defaults.add(str(com_retry(partial(store.GetDefaultFolder, kind)).EntryID))
            # 경로는 내보내지 않고 PST 파일 스토어인지만 알린다(대용량 백업을 고를 때 안내).
            pst = False
            with suppress(Exception):
                pst = str(store.FilePath).lower().endswith(".pst")
            walk(com_retry(store.GetRootFolder), str(store.StoreID), 0, defaults, pst)
        return result

    def folder(self, entry_id: str, store_id: str) -> Any:
        return com_retry(lambda: self.ns.GetFolderFromID(entry_id, store_id))

    def list_items(self, folder: ComFolder, since_utc: datetime | None) -> Iterator[CopyRef]:
        f = self.folder(folder.entry_id, folder.store_id)
        flt = ""
        if since_utc is not None:
            flt = f"@SQL=\"{COL_LAST_MOD}\" > '{since_utc.astimezone(UTC):%Y-%m-%d %H:%M:%S}'"
        table = com_retry(lambda: f.GetTable(flt, OL_USER_ITEMS))
        cols = table.Columns
        cols.RemoveAll()
        for c in ("EntryID", COL_SEARCH_KEY, COL_MESSAGE_ID, COL_LAST_MOD, COL_RECEIVED, COL_CATEGORIES):
            cols.Add(c)
        while not table.EndOfTable:
            r = table.GetNextRow()
            entry_id = str(r.Item(1))
            search_key = r.BinaryToString(2)
            yield CopyRef(
                copy_key=entry_id,
                entry_id=entry_id,
                search_key=search_key.lower() if search_key else None,
                message_id=(r.Item(3) or None),
                last_modified=_iso(r.Item(4)),
                received_at=_iso(r.Item(5)),
                categories=r.Item(6) or None,
            )

    def fetch(self, ref: CopyRef, folder: ComFolder) -> Captured:
        item = com_retry(lambda: self.ns.GetItemFromID(ref.entry_id, folder.store_id))
        with tempfile.TemporaryDirectory(prefix="mailmgr-msg-") as tmp:
            path = Path(tmp) / "item.msg"
            com_retry(lambda: item.SaveAs(str(path), OL_MSG_UNICODE))
            item = None  # COM 참조를 바로 놓는다(남아 있으면 Outlook이 종료되지 않는다)
            data = path.read_bytes()
        bag, attachments = parse_msg(data)
        return Captured(format="msg", bag=bag, attachment_data=attachments, raw_bytes=data)


class ComConnection:
    """동기화 흐름이 쓰는 연결: 메일함 어댑터를 주고, 닫을 때 Outlook 수명 규칙을 따른다."""

    def __init__(self, session: OutlookSession) -> None:
        self.session = session

    def mailbox(self) -> OutlookMailbox:
        return OutlookMailbox(self.session)

    def close(self) -> None:
        self.session.close()


def connect_outlook(launch: bool) -> ComConnection:
    """`launch`가 거짓이면 실행 중인 Outlook에만 붙는다(1시간 작업)."""
    return ComConnection(OutlookSession.launch() if launch else OutlookSession.attach())
