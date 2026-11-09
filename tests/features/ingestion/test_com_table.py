"""Outlook을 띄우지 않고 Table의 열 이름과 반환 형식을 검증한다."""

from datetime import UTC, datetime
from types import SimpleNamespace

from mailmgr.features.ingestion.adapters.outlook_com import (
    COL_LAST_MOD,
    COL_MESSAGE_ID,
    COL_SEARCH_KEY,
    ComFolder,
    OutlookMailbox,
)


def test_table_reads_received_time_in_utc_and_categories_as_string() -> None:
    added: list[str] = []
    columns = SimpleNamespace(RemoveAll=lambda: None, Add=added.append)
    values = [
        "EID-1",
        b"search",
        "<m@example.test>",
        datetime(2026, 7, 1, tzinfo=UTC),
        datetime(2026, 4, 1, tzinfo=UTC),
        "프로젝트, 긴급",
    ]
    row = SimpleNamespace(Item=lambda i: values[i - 1], BinaryToString=lambda i: "ABCD")
    table = SimpleNamespace(Columns=columns, EndOfTable=False)

    def next_row() -> SimpleNamespace:
        table.EndOfTable = True
        return row

    table.GetNextRow = next_row
    folder = SimpleNamespace(GetTable=lambda flt, kind: table)
    mailbox = OutlookMailbox(
        SimpleNamespace(namespace=SimpleNamespace(GetFolderFromID=lambda eid, sid: folder))
    )
    refs = list(mailbox.list_items(ComFolder("folder", "store", "받은 편지함"), None))
    assert added == [
        "EntryID",
        COL_SEARCH_KEY,
        COL_MESSAGE_ID,
        COL_LAST_MOD,
        "http://schemas.microsoft.com/mapi/proptag/0x0E060040",
        "Categories",
    ]
    assert len(refs) == 1
    assert refs[0].received_at == "2026-04-01T00:00:00Z"
    assert refs[0].categories == "프로젝트, 긴급"
    assert refs[0].search_key == "abcd"
