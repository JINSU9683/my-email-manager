"""PoC-2: PST 식별자(NID)와 마지막 수정 시각이 Outlook 조작에 어떻게 반응하는지 확인한다.

실행: .venv\\Scripts\\python.exe poc\\poc2_identity.py <원본 PST> <작업 폴더>

원본 PST는 건드리지 않는다. 작업 폴더에 복사본을 만들고, 복사본만 Outlook에 잠시 연결해
메일 이동·읽음 표시·플래그 변경을 한 뒤 연결을 해제하고 pypff로 다시 읽어 비교한다.
Outlook은 이 스크립트가 켰고 사용자가 창을 열지 않았을 때만 종료한다.
화면에는 메일 내용 없이 비교 결과만 출력한다.
"""

from __future__ import annotations

import json
import os
import shutil
import struct
import subprocess
import sys
import time

import pypff
import pythoncom
import pywintypes
import win32com.client

PR_SEARCH_KEY = 0x300B
PR_RECORD_KEY = 0x0FF9
PR_LAST_MODIFICATION_TIME = 0x3008
PR_INTERNET_MESSAGE_ID = 0x1035
PR_MESSAGE_FLAGS = 0x0E07
MSGFLAG_READ = 0x1
RPC_E_SERVERCALL_RETRYLATER = -2147417846
RPC_E_CALL_REJECTED = -2147418111


def props(item) -> dict:
    return {e.entry_type: e for e in item.get_record_set(0).entries}


def snapshot(pst_path: str) -> dict:
    """PST를 읽어 {SearchKey: 상태}와 스토어 RecordKey를 돌려준다."""
    f = pypff.file()
    f.open(os.path.abspath(pst_path))
    try:
        store_key = props(f.message_store)[PR_RECORD_KEY].data
        items: dict[str, dict] = {}

        def walk(folder, path):
            for i in range(folder.number_of_sub_messages):
                m = folder.get_sub_message(i)
                p = props(m)
                items[p[PR_SEARCH_KEY].data.hex()] = {
                    "nid": m.identifier,
                    "folder": path,
                    "subject": m.subject,
                    "mtime": str(p[PR_LAST_MODIFICATION_TIME].data_as_datetime),
                    "read": bool(p[PR_MESSAGE_FLAGS].data_as_integer & MSGFLAG_READ)
                    if PR_MESSAGE_FLAGS in p
                    else None,
                }
            for sub in folder.sub_folders:
                walk(sub, f"{path}/{sub.name}")

        walk(f.root_folder, "")
        return {"store_record_key": store_key.hex(), "items": items}
    finally:
        f.close()


def entry_id(store_record_key: str, nid: int) -> str:
    """MS-PST ENTRYID: 플래그 4바이트(0) + 스토어 RecordKey 16바이트 + NID 4바이트(LE)."""
    return ("00000000" + store_record_key + struct.pack("<I", nid).hex()).upper()


def retry(fn, *args, tries: int = 20):
    """기동 직후 Outlook이 호출을 거절하면 잠시 뒤 다시 시도한다."""
    for _ in range(tries):
        try:
            return fn(*args)
        except pywintypes.com_error as exc:
            if exc.hresult not in (RPC_E_SERVERCALL_RETRYLATER, RPC_E_CALL_REJECTED):
                raise
            time.sleep(0.5)
    return fn(*args)


def outlook_running() -> bool:
    out = subprocess.run(
        ["tasklist", "/FI", "IMAGENAME eq OUTLOOK.EXE", "/NH"], capture_output=True, text=True
    ).stdout
    return "OUTLOOK.EXE" in out.upper()


def wait_unlocked(path: str, timeout: float = 120) -> float:
    """Outlook이 PST 잠금을 풀 때까지 기다린 시간을 돌려준다."""
    start = time.time()
    while time.time() - start < timeout:
        try:
            with open(path, "r+b"):
                return time.time() - start
        except PermissionError:
            time.sleep(1)
    raise TimeoutError(path)


def manipulate(work_pst: str, before: dict) -> dict:
    """복사본을 Outlook에 연결해 조작하고, 대상 메일의 SearchKey와 COM EntryID를 기록한다."""
    started_by_us = not outlook_running()
    pythoncom.CoInitialize()
    app = retry(win32com.client.Dispatch, "Outlook.Application")
    ns = retry(app.GetNamespace, "MAPI")
    log: dict = {"started_by_us": started_by_us}

    retry(ns.AddStore, work_pst)
    store = next(s for s in ns.Stores if (s.FilePath or "").lower() == work_pst.lower())
    root = store.GetRootFolder()

    by_folder: dict[str, list[tuple[str, dict]]] = {}
    for sk, it in before["items"].items():
        by_folder.setdefault(it["folder"].rsplit("/", 1)[-1], []).append((sk, it))
    inbox = sorted(by_folder["받은 편지함"], key=lambda x: x[1]["nid"])

    # 1) 구성한 EntryID로 COM에서 같은 메일을 찾을 수 있는지
    eid_checks = []
    for sk, it in inbox[:5]:
        eid = entry_id(before["store_record_key"], it["nid"])
        try:
            item = ns.GetItemFromID(eid, store.StoreID)
            eid_checks.append(
                {"constructed_equals_com": item.EntryID.upper() == eid, "subject_match": item.Subject == it["subject"]}
            )
        except pywintypes.com_error as exc:
            eid_checks.append({"error": exc.hresult})
    log["entryid_checks"] = eid_checks

    def get(sk: str):
        return ns.GetItemFromID(entry_id(before["store_record_key"], before["items"][sk]["nid"]), store.StoreID)

    targets = {
        "moved": inbox[0][0],
        "read_toggled_no_save": inbox[1][0],
        "read_toggled_save": inbox[2][0],
        "flagged_save": inbox[3][0],
        "untouched": inbox[4][0],
    }
    log["targets"] = targets
    time.sleep(2)  # 수정 시각 비교가 초 단위로 구분되도록 한다

    # 2) 같은 PST 안에서 폴더 이동
    dest = root.Folders["지운 편지함"]
    moved = get(targets["moved"]).Move(dest)
    log["moved_entryid_after"] = moved.EntryID.upper()

    # 3) 읽음 표시 변경 (저장 없이 / 저장)
    a = get(targets["read_toggled_no_save"])
    a.UnRead = not a.UnRead
    b = get(targets["read_toggled_save"])
    b.UnRead = not b.UnRead
    b.Save()

    # 4) 플래그(후속 조치) 변경 후 저장
    c = get(targets["flagged_save"])
    c.FlagRequest = "후속 조치"
    c.MarkAsTask(2)  # olMarkThisWeek
    c.Save()
    del a, b, c, moved

    # 연결 해제와 종료
    retry(ns.RemoveStore, root)
    del root, store
    explorers = app.Explorers.Count
    log["explorers_open"] = explorers
    if started_by_us and explorers == 0:
        app.Quit()
        log["quit"] = True
    del ns, app
    pythoncom.CoUninitialize()
    return log


def main() -> None:
    src, work_dir = os.path.abspath(sys.argv[1]), os.path.abspath(sys.argv[2])
    os.makedirs(work_dir, exist_ok=True)
    work_pst = os.path.join(work_dir, "poc2_work.pst")
    shutil.copyfile(src, work_pst)

    before = snapshot(work_pst)
    log = manipulate(work_pst, before)
    log["unlock_wait_s"] = round(wait_unlocked(work_pst), 1)
    after = snapshot(work_pst)

    result: dict = {"log": {k: v for k, v in log.items() if k != "targets"}, "targets": {}}
    for name, sk in log["targets"].items():
        b, a = before["items"][sk], after["items"].get(sk)
        result["targets"][name] = {
            "found_after": a is not None,
            "nid_same": a is not None and a["nid"] == b["nid"],
            "folder_changed": a is not None and a["folder"] != b["folder"],
            "mtime_changed": a is not None and a["mtime"] != b["mtime"],
            "read_before": b["read"],
            "read_after": a and a["read"],
        }
    moved_after = after["items"].get(log["targets"]["moved"])
    if moved_after:
        result["moved_entryid_matches_constructed"] = log["moved_entryid_after"] == entry_id(
            after["store_record_key"], moved_after["nid"]
        )
    result["store_record_key_same"] = before["store_record_key"] == after["store_record_key"]
    result["message_count"] = {"before": len(before["items"]), "after": len(after["items"])}
    result["other_mtime_changed"] = sum(
        1
        for sk, b in before["items"].items()
        if sk not in log["targets"].values() and after["items"].get(sk, {}).get("mtime") != b["mtime"]
    )
    print(json.dumps(result, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
