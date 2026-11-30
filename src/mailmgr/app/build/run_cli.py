"""스케줄러 CLI: 같은 데이터 폴더의 서버에 위임하거나 실행권을 잡고 직접 실행한다."""

from __future__ import annotations

import json
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from mailmgr.app.assembly import notify_decisions, open_store
from mailmgr.app.build.runs import log_run
from mailmgr.app.build.worker import BuildWorker, enqueue
from mailmgr.app.config import Settings
from mailmgr.app.reset import pending_reset
from mailmgr.core.jobs import AlreadyRunningError, RunLock


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args: object, **kwargs: object) -> None:
        return None


def request_server(settings: Settings, kind: str) -> bool:
    """다른 데이터 폴더를 연 서버에는 요청하지 않는다. 프록시·리다이렉트를 거치지 않는다."""
    opener = build_opener(ProxyHandler({}), _NoRedirect())
    base = f"http://127.0.0.1:{settings.port}"
    try:
        with opener.open(base + "/api/setup", timeout=2) as response:
            setup = json.load(response)
        if Path(setup["data_dir"]).resolve() != settings.data_dir.resolve():
            return False
    except (URLError, OSError, ValueError, KeyError):
        return False
    url = "/api/notify" if kind == "notify" else f"/api/runs/{kind}"
    try:
        request = Request(base + url, data=b"", method="POST")  # noqa: S310 - 고정 루프백 HTTP 주소
        with opener.open(request, timeout=10) as response:
            return bool(response.status == 200)
    except HTTPError as exc:
        raise RuntimeError("서버가 실행 요청을 거부했습니다") from exc
    except (URLError, OSError):
        # 요청이 서버에 도착한 뒤 응답만 끊겼을 수도 있다. 실행권으로 중복 실행을 막는다.
        return False


def run_once(settings: Settings, kind: str) -> int:
    try:
        if request_server(settings, kind):
            log_run(settings, kind, "requested")
            return 0
    except RuntimeError:
        log_run(settings, kind, "rejected")
        return 1
    if pending_reset(settings.data_dir):
        # 초기화를 기다리는 옛 DB에 새 메일을 넣지 않는다. 서버를 켜면 바꾼 뒤 처음 가져오기가 돈다.
        log_run(settings, kind, "reset_pending")
        return 0
    try:
        with RunLock(settings.data_dir):
            store = open_store(settings.data_dir, settings.config_dir)
            try:
                if kind == "notify":
                    notify_decisions(store, settings)
                    return 0
                bid = enqueue(store, kind)
                if bid is None:
                    log_run(settings, kind, "skipped")
                    return 0
                worker = BuildWorker(settings)
                while True:
                    state = store.writer.execute("SELECT state FROM build WHERE id=?", (bid,)).fetchone()[0]
                    if state in {"done", "failed", "paused"}:
                        return 1 if state == "failed" else 0
                    if not worker.run_next(store):
                        return 1
            finally:
                store.close()
    except AlreadyRunningError:
        log_run(settings, kind, "locked")
        return 0
    except Exception:
        log_run(settings, kind, "failed")
        return 1
