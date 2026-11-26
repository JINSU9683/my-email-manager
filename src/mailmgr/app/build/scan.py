"""확인: 등록된 PST와 Outlook 감시 폴더의 날짜별 메일 수(초기 구축 설계 "가져오기 시작일").

본문·첨부는 읽지 않고 받은(없으면 보낸) 시각만 본다. 결과에는 원천 이름·메일 수·날짜만 남는다.
확인 때문에 Outlook을 띄우지 않는다. 한 번에 하나만 돌고 중지할 수 있다.
"""

from __future__ import annotations

import json
import threading
from collections import Counter
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from mailmgr.core.outlook import OutlookUnavailableError
from mailmgr.core.store import Store, now_utc
from mailmgr.features.ingestion.adapters.outlook_com import ComFolder, connect_outlook
from mailmgr.features.ingestion.adapters.pst import PstLockedError, PstReader, item_props
from mailmgr.features.ingestion.domain.props import (
    PR_CLIENT_SUBMIT_TIME,
    PR_MESSAGE_DELIVERY_TIME,
    MessageBag,
    iso_utc,
)

SCAN_KEY = "capture.scan"
Progress = Callable[[int, int], None]  # (읽은 수 증가, 전체 수 증가)


class ScanStopped(Exception):
    """사용자가 확인을 중지했다."""


def local_day(stamp: str | None) -> str | None:
    if not stamp:
        return None
    return datetime.fromisoformat(stamp.replace("Z", "+00:00")).astimezone().date().isoformat()


def _summary(days: Counter[str], dateless: int) -> dict[str, Any]:
    return {
        "count": sum(days.values()) + dateless,
        "dateless": dateless,
        "oldest": min(days) if days else None,
        "newest": max(days) if days else None,
        "days": dict(sorted(days.items())),
    }


def count_pst(path: Path, stop: threading.Event, progress: Progress) -> dict[str, Any]:
    """PST 하나의 날짜별 메일 수. 원본 확보와 같은 폴더·항목을 같은 시각 규칙으로 센다."""
    days: Counter[str] = Counter()
    dateless = 0
    with PstReader(path) as reader:
        folders = reader.folders()
        progress(0, sum(f.count for f in folders))
        for folder in folders:
            for _, msg in reader.messages(folder.nid):
                if stop.is_set():
                    raise ScanStopped
                bag = MessageBag(props=item_props(msg))
                day = local_day(
                    iso_utc(bag.time(PR_MESSAGE_DELIVERY_TIME)) or iso_utc(bag.time(PR_CLIENT_SUBMIT_TIME))
                )
                if day is None:
                    dateless += 1
                else:
                    days[day] += 1
                progress(1, 0)
    return _summary(days, dateless)


def count_outlook(folders: list[ComFolder], stop: threading.Event, progress: Progress) -> dict[str, Any]:
    """실행 중인 Outlook의 감시 폴더 목록 표에서 받은 시각만 센다. 꺼져 있으면 OutlookUnavailableError."""
    session = connect_outlook(False)
    try:
        mailbox = session.mailbox()
        days: Counter[str] = Counter()
        dateless = 0
        for folder in folders:
            for ref in mailbox.list_items(folder, None):
                if stop.is_set():
                    raise ScanStopped
                day = local_day(ref.received_at)
                if day is None:
                    dateless += 1
                else:
                    days[day] += 1
                progress(1, 1)
        return _summary(days, dateless)
    finally:
        session.close()


def run_scan(data_dir: Path, stop: threading.Event, progress: Progress) -> dict[str, Any]:
    store = Store(data_dir)
    try:
        sources = store.writer.execute(
            "SELECT id,kind,path,display_name,store_record_key FROM source WHERE status!='unregistered'"
            " ORDER BY id"
        ).fetchall()
        folders = {
            int(s["id"]): [
                ComFolder(f["folder_key"], s["store_record_key"], f["path"])
                for f in store.writer.execute(
                    "SELECT folder_key,path FROM folder WHERE source_id=? AND watched=1 ORDER BY id",
                    (s["id"],),
                )
            ]
            for s in sources
            if s["kind"] == "outlook"
        }
    finally:
        store.close()
    items: list[dict[str, Any]] = []
    for s in sources:
        line: dict[str, Any] = {"id": s["id"], "kind": s["kind"], "name": s["display_name"]}
        try:
            if s["kind"] == "pst":
                line.update(count_pst(Path(s["path"]), stop, progress), status="ok")
            elif folders.get(int(s["id"])):
                line.update(count_outlook(folders[int(s["id"])], stop, progress), status="ok")
            else:
                continue
        except ScanStopped:
            raise
        except OutlookUnavailableError:
            line["status"] = "unavailable"
        except PstLockedError:
            line["status"] = "locked"
        except Exception:  # 원천 하나를 읽지 못해도 나머지 요약은 보인다
            line["status"] = "error"
        items.append(line)
    days: Counter[str] = Counter()
    for line in items:
        days.update(line.get("days", {}))
    return {
        "scanned_at": now_utc(),
        "sources": [{k: v for k, v in line.items() if k != "days"} for line in items],
        "days": dict(sorted(days.items())),
        "dateless": sum(line.get("dateless", 0) for line in items),
    }


def save_scan(data_dir: Path, result: dict[str, Any]) -> None:
    store = Store(data_dir)
    try:
        with store.batch() as conn:
            conn.execute(
                "INSERT INTO setting VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (SCAN_KEY, json.dumps(result)),
            )
    finally:
        store.close()


class ScanRunner:
    """서버 메모리의 확인 한 건. 진행률·결과·중지 신호를 가진다."""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir
        self._guard = threading.Lock()
        self._stop = threading.Event()
        self._state: dict[str, Any] = {"state": "idle", "done": 0, "total": 0, "error": None}

    def status(self) -> dict[str, Any]:
        with self._guard:
            return dict(self._state)

    def start(self) -> dict[str, Any]:
        with self._guard:
            if self._state["state"] == "running":
                return dict(self._state)
            self._stop = threading.Event()
            self._state = {"state": "running", "done": 0, "total": 0, "error": None}
            stop = self._stop
        threading.Thread(target=self._run, args=(stop,), name="mailmgr-scan", daemon=True).start()
        return self.status()

    def stop(self) -> None:
        self._stop.set()

    def _progress(self, done: int, total: int) -> None:
        with self._guard:
            self._state["done"] += done
            self._state["total"] += total

    def _finish(self, **values: Any) -> None:
        with self._guard:
            self._state.update(values)

    def _run(self, stop: threading.Event) -> None:
        try:
            result = run_scan(self.data_dir, stop, self._progress)
            save_scan(self.data_dir, result)
            self._finish(state="done")
        except ScanStopped:
            self._finish(state="stopped")
        except Exception as exc:  # 화면에 실패를 보이고 서버는 계속 돈다
            self._finish(state="failed", error=str(exc) or type(exc).__name__)
