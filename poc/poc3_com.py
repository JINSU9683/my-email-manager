"""PoC-3: Outlook COM으로 증분 조회(GetTable), .msg 저장, 창 없는 기동·종료, 보안 경고 여부를 확인한다.

실행: .venv\\Scripts\\python.exe poc\\poc3_com.py <원본 PST> <작업 폴더>

원본 PST는 건드리지 않는다. 작업 폴더의 복사본만 Outlook에 잠시 연결한다.
보호 대상 속성(본문, 수신자 등)을 읽을 때 보안 경고가 뜨면 호출이 멈추므로
바깥에서 시간 제한을 걸고 실행한다. 화면에는 메일 내용 없이 측정값만 출력한다.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import shutil
import subprocess
import sys
import time

import olefile
import pythoncom
import pywintypes
import win32com.client

RPC_RETRY = (-2147417846, -2147418111)  # RPC_E_SERVERCALL_RETRYLATER, RPC_E_CALL_REJECTED
OL_USER_ITEMS = 0
OL_MSG_UNICODE = 9
PT = "http://schemas.microsoft.com/mapi/proptag/"
COL_SEARCH_KEY = PT + "0x300B0102"
COL_MESSAGE_ID = PT + "0x1035001F"
COL_LAST_MOD = PT + "0x30080040"
COL_TRANSPORT_HEADERS = PT + "0x007D001F"


def retry(fn, *args, tries: int = 40):
    for _ in range(tries):
        try:
            return fn(*args)
        except pywintypes.com_error as exc:
            if exc.hresult not in RPC_RETRY:
                raise
            time.sleep(0.5)
        except AttributeError:
            # 기동 직후에는 형식 정보가 준비되지 않아 동적 디스패치가 속성을 찾지 못할 수 있다.
            time.sleep(0.5)
    return fn(*args)


def outlook_running() -> bool:
    out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq OUTLOOK.EXE", "/NH"], capture_output=True, text=True).stdout
    return "OUTLOOK.EXE" in out.upper()


def timed(fn):
    start = time.perf_counter()
    value = fn()
    return value, round(time.perf_counter() - start, 3)


def wait_unlocked(path: str, timeout: float = 120) -> float:
    start = time.time()
    while time.time() - start < timeout:
        try:
            with open(path, "r+b"):
                return time.time() - start
        except PermissionError:
            time.sleep(1)
    raise TimeoutError(path)


def list_table(folder, dasl_filter: str | None = None) -> list[dict]:
    """GetTable로 EntryID·SearchKey·Message-ID·수정 시각만 가져온다(본문은 읽지 않는다)."""
    table = folder.GetTable(dasl_filter or "", OL_USER_ITEMS)
    cols = table.Columns
    cols.RemoveAll()
    for c in ("EntryID", COL_SEARCH_KEY, COL_MESSAGE_ID, COL_LAST_MOD):
        cols.Add(c)
    rows = []
    while not table.EndOfTable:
        r = table.GetNextRow()
        rows.append(
            {
                "entry_id": r.Item(1),
                "search_key": r.BinaryToString(2),
                "message_id": r.Item(3),
                "last_mod": str(r.Item(4)),
            }
        )
    return rows


def msg_props(path: str) -> dict:
    """.msg(복합 문서)에서 수집에 필요한 속성 스트림이 있는지 olefile로 확인한다."""
    with olefile.OleFileIO(path) as ole:
        names = {"/".join(e) for e in ole.listdir()}

        def stream(tag: str) -> bytes | None:
            name = f"__substg1.0_{tag}"
            return ole.openstream(name).read() if name in names else None

        sk = stream("300B0102")
        mid = stream("1035001F")
        return {
            "search_key": sk.hex().upper() if sk else None,
            "message_id": mid.decode("utf-16-le") if mid else None,
            "has_rtf_compressed": stream("10090102") is not None,
            "has_html": stream("10130102") is not None,
            "has_conversation_index": stream("00710102") is not None,
            "attachment_storages": sum(1 for n in names if n.startswith("__attach_version1.0_") and n.count("/") == 0),
            "attachment_entries": len({n.split("/")[0] for n in names if n.startswith("__attach_version1.0_")}),
        }


def main() -> None:
    src, work_dir = os.path.abspath(sys.argv[1]), os.path.abspath(sys.argv[2])
    os.makedirs(work_dir, exist_ok=True)
    work_pst = os.path.join(work_dir, "poc3_work.pst")
    shutil.copyfile(src, work_pst)
    result: dict = {}

    started_by_us = not outlook_running()
    result["started_by_us"] = started_by_us
    pythoncom.CoInitialize()
    t0 = time.perf_counter()
    app = retry(win32com.client.Dispatch, "Outlook.Application")
    ns = retry(lambda: app.GetNamespace("MAPI"))
    retry(lambda: ns.Stores.Count)
    result["startup_s"] = round(time.perf_counter() - t0, 2)
    result["explorers_after_start"] = app.Explorers.Count  # 0이면 창 없이 떴다

    retry(ns.AddStore, work_pst)
    store = next(s for s in ns.Stores if (s.FilePath or "").lower() == work_pst.lower())
    root = store.GetRootFolder()
    inbox = root.Folders["받은 편지함"]
    sent = root.Folders["보낸 편지함"]

    # 1) 전체 목록: 폴더별 EntryID 목록 비교에 쓰는 비용
    rows_inbox, t_inbox = timed(lambda: list_table(inbox))
    rows_sent, t_sent = timed(lambda: list_table(sent))
    n = len(rows_inbox) + len(rows_sent)
    result["table_full"] = {
        "rows": n,
        "seconds": round(t_inbox + t_sent, 3),
        "ms_per_row": round((t_inbox + t_sent) * 1000 / n, 3),
        "search_key_present": sum(bool(r["search_key"]) for r in rows_inbox + rows_sent),
        "message_id_present": sum(bool(r["message_id"]) for r in rows_inbox + rows_sent),
    }

    # 2) 증분 조회: 기준 시각 이후 저장된 항목만 나오는지(DASL, 한국어 로캘에서 날짜 형식 확인)
    cutoff = dt.datetime.now()
    time.sleep(2)
    target = ns.GetItemFromID(rows_inbox[10]["entry_id"], store.StoreID)
    target.FlagRequest = "후속 조치"
    target.MarkAsTask(2)
    target.Save()
    del target
    filters = {
        "dasl_local": f'@SQL="{COL_LAST_MOD}" > \'{cutoff:%Y-%m-%d %H:%M:%S}\'',
        "dasl_utc": f'@SQL="{COL_LAST_MOD}" > \'{cutoff.astimezone(dt.timezone.utc):%Y-%m-%d %H:%M:%S}\'',
        "jet_local": f"[LastModificationTime] > '{cutoff:%Y-%m-%d %H:%M}'",
    }
    result["incremental"] = {}
    for name, flt in filters.items():
        try:
            rows, secs = timed(lambda flt=flt: list_table(inbox, flt))
            result["incremental"][name] = {
                "rows": len(rows),
                "hit_target": any(r["entry_id"] == rows_inbox[10]["entry_id"] for r in rows),
                "seconds": secs,
            }
        except pywintypes.com_error as exc:
            result["incremental"][name] = {"error": hex(exc.hresult & 0xFFFFFFFF)}

    # 3) 보호 대상 속성 읽기: 경고가 뜨면 여기서 멈춘다
    item = ns.GetItemFromID(rows_inbox[0]["entry_id"], store.StoreID)
    guard = {}
    for label, fn in {
        "Body": lambda: len(item.Body),
        "HTMLBody": lambda: len(item.HTMLBody),
        "SenderEmailAddress": lambda: bool(item.SenderEmailAddress),
        "Recipients": lambda: item.Recipients.Count and bool(item.Recipients.Item(1).Address),
        "PropertyAccessor transport headers": lambda: len(item.PropertyAccessor.GetProperty(COL_TRANSPORT_HEADERS)),
    }.items():
        try:
            _, secs = timed(fn)
            guard[label] = {"ok": True, "seconds": secs}
        except pywintypes.com_error as exc:
            guard[label] = {"ok": False, "error": hex(exc.hresult & 0xFFFFFFFF)}
    result["guarded_reads"] = guard

    # 4) .msg 저장(보호 대상 SaveAs) 후 내용 확인. 첨부가 있는 메일로 시험한다.
    with_att = next(
        r for r in rows_inbox if ns.GetItemFromID(r["entry_id"], store.StoreID).Attachments.Count > 0
    )
    msg_item = ns.GetItemFromID(with_att["entry_id"], store.StoreID)
    att_count = msg_item.Attachments.Count
    msg_path = os.path.join(work_dir, "saved.msg")
    _, save_secs = timed(lambda: msg_item.SaveAs(msg_path, OL_MSG_UNICODE))
    del msg_item, item
    props = msg_props(msg_path)
    result["msg_save"] = {
        "seconds": save_secs,
        "bytes": os.path.getsize(msg_path),
        "search_key_matches_table": props["search_key"] == (with_att["search_key"] or "").upper(),
        "message_id_matches_table": props["message_id"] == with_att["message_id"],
        "has_rtf_compressed": props["has_rtf_compressed"],
        "has_html": props["has_html"],
        "has_conversation_index": props["has_conversation_index"],
        "attachments_in_outlook": att_count,
        "attachments_in_msg": props["attachment_entries"],
    }

    retry(ns.RemoveStore, root)
    del root, store, inbox, sent
    explorers = app.Explorers.Count
    result["explorers_at_end"] = explorers
    if started_by_us and explorers == 0:
        app.Quit()
        result["quit"] = True
    del ns, app
    pythoncom.CoUninitialize()
    result["unlock_wait_s"] = round(wait_unlocked(work_pst), 1)
    deadline = time.time() + 30
    while outlook_running() and time.time() < deadline:
        time.sleep(1)
    result["outlook_running_after"] = outlook_running()
    print(json.dumps(result, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
