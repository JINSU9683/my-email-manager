"""가져오기 초기화 API(가져오기 초기화 설계 "흐름"). 요청 파일만 쓰고 서버 다시 켜기를 요청한다."""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import Any

from fastapi import APIRouter, BackgroundTasks, HTTPException
from pydantic import BaseModel

from mailmgr.app import reset
from mailmgr.app.build.cache import SummaryCache
from mailmgr.app.config import Settings
from mailmgr.app.reset import backups, delete_backup, pending_reset, request_reset
from mailmgr.core.store import Store
from mailmgr.core.store.db import now_utc

ERROR_FILE = "reset-error.json"
# 폴더 크기는 어림값이면 되고 재는 데 폴더 전체를 훑는다. 한 번 잰 값을 이 시간 동안 쓴다.
SIZE_TTL_S = 3600.0


class ResetIn(BaseModel):
    confirmed: bool = False


class BackupIn(BaseModel):
    name: str


def restartable() -> bool:
    """serve.cmd가 다시 켜 주는 서버인지. 아니면 끝내지 않고 다시 켜 달라고 안내한다."""
    return os.environ.get("MAILMGR_RESTARTABLE") == "1"


def reset_router(
    get_store: Callable[[], Store], settings: Settings, request_restart: Callable[[], None]
) -> APIRouter:
    r = APIRouter(prefix="/api/reset")
    sizes = SummaryCache(SIZE_TTL_S)

    def size(path: Path) -> int:
        return sizes.get_or_compute(None, path, lambda: reset.folder_size(path))

    @r.get("")
    def status() -> dict[str, Any]:
        with closing(get_store().reader()) as conn:
            mails = int(conn.execute("SELECT COUNT(*) FROM mail").fetchone()[0])
            row = conn.execute("SELECT value FROM setting WHERE key='reset.last'").fetchone()
        error = settings.data_dir / ERROR_FILE
        blocked = json.loads(error.read_text(encoding="utf-8"))["message"] if error.exists() else None
        found = backups(settings.data_dir, size)
        return {
            "pending": pending_reset(settings.data_dir),
            "restartable": restartable(),
            "data_dir": str(settings.data_dir),
            "data_bytes": size(settings.data_dir),
            "mails": mails,
            "backups": [{"name": name, "bytes": bytes_} for name, bytes_ in found],
            "last": json.loads(row[0]) if row else None,
            "blocked": blocked,
        }

    @r.post("/import")
    def request(body: ResetIn, background: BackgroundTasks) -> dict[str, bool]:
        if not body.confirmed:
            raise HTTPException(400, "초기화 확인을 먼저 고르세요")
        request_reset(settings.data_dir, now=now_utc())
        again = restartable()
        if again:
            # 응답을 보낸 뒤 끝낸다. serve.cmd가 종료 코드를 보고 다시 켜며 시작할 때 폴더를 바꾼다.
            background.add_task(request_restart)
        return {"restarting": again}

    @r.post("/backups/delete")
    def delete(body: BackupIn) -> dict[str, str]:
        try:
            delete_backup(settings.data_dir, body.name)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {"status": "ok"}

    return r
