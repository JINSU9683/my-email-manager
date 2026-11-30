"""지금 AI 정리를 강제 종료·정상 종료·일시정지 뒤 이어 하는 E2E(가져오기 초기화 설계 2절).

실제 서버 프로세스(e2e_serve_fake_llm.py)를 띄우고 HTTP로 지금 AI 정리를 요청한다. 모델은 로컬 가짜다.
끊지 않은 실행과 결과가 같고, 같은 항목을 두 번 저장하지 않으며, 다시 부른 모델 호출은 끊길 때 돌던
호출(동시 처리 칸 4개) 이하인지 본다.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any
from urllib.request import Request, urlopen

import pytest

from mailmgr.app.assembly import open_store

pytestmark = pytest.mark.timing

MAILS = 12
LANES = 4
SCRIPT = Path(__file__).with_name("e2e_serve_fake_llm.py")


def _seed(data: Path) -> None:
    store = open_store(data)
    try:
        for mid in range(1, MAILS + 1):
            with store.batch() as c:
                c.execute(
                    "INSERT INTO mail(id,subject,received_at,created_at) VALUES (?,?,?,?)",
                    (mid, str(mid), f"2026-11-{mid:02d}", "2026-11-09"),
                )
                c.execute(
                    "INSERT INTO mail_body(mail_id,body_source,new_body_md,normalizer_version)"
                    " VALUES (?,'plain',?,1)",
                    (mid, "업무 자료 " * 50),
                )
                blob = store.blobs.put(str(mid).encode())
                c.execute(
                    "INSERT INTO attachment(mail_id,ordinal,filename,blob_hash,method)"
                    " VALUES (?,0,?,?,'file')",
                    (mid, f"{mid}.txt", blob),
                )
                c.execute(
                    "INSERT INTO attachment_text(blob_hash,status,text_md,extractor,extractor_version,"
                    "created_at) VALUES (?,'done',?,'test',1,'2026-11-09')",
                    (blob, str(mid)),
                )
    finally:
        store.close()


def _port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class Server:
    def __init__(self, root: Path) -> None:
        self.root, self.port = root, _port()
        self.calls = root / "calls.txt"
        self.proc: subprocess.Popen[bytes] | None = None

    def start(self) -> None:
        env = {**os.environ, "MAILMGR_CONFIG_DIR": str(self.root / "config")}
        log = (self.root / "server.log").open("ab")
        self.proc = subprocess.Popen(
            [
                sys.executable,
                str(SCRIPT),
                "--data-dir",
                str(self.root / "data"),
                "--config-dir",
                str(self.root / "config"),
                "--port",
                str(self.port),
                "--calls",
                str(self.calls),
            ],
            stdout=log,
            stderr=log,
            env=env,
        )
        self.wait(lambda: self.get("/api/health") is not None, "서버 시작")

    def url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    def get(self, path: str) -> Any:
        try:
            with urlopen(self.url(path), timeout=2) as response:  # noqa: S310 -- 루프백
                return json.load(response)
        except OSError:
            return None

    def post(self, path: str, body: dict[str, Any] | None = None) -> Any:
        data = json.dumps(body).encode() if body is not None else b""
        request = Request(  # noqa: S310 -- 루프백
            self.url(path), data=data, method="POST", headers={"Content-Type": "application/json"}
        )
        with urlopen(request, timeout=10) as response:  # noqa: S310
            return json.load(response)

    def wait(self, ready: Any, what: str, timeout: float = 120) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if ready():
                return
            assert self.proc is None or self.proc.poll() is None or what == "종료", (
                f"{what} 중 서버가 끝남:\n"
                + (self.root / "server.log").read_text(encoding="utf-8", errors="replace")
            )
            time.sleep(0.2)
        raise AssertionError(f"{what} 시간 초과")

    def call_lines(self) -> list[str]:
        return self.calls.read_text(encoding="utf-8").splitlines() if self.calls.exists() else []

    def build_state(self, bid: int) -> str | None:
        status = self.get("/api/builds/current")
        if status is None:
            return None
        return next((b["state"] for b in status["items"] if b["id"] == bid), None)

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait(30)


def _results(data: Path) -> dict[str, int]:
    store = open_store(data)
    try:

        def one(sql: str) -> int:
            return int(store.writer.execute(sql).fetchone()[0])

        return {
            "mails": one("SELECT COUNT(*) FROM mail_interpretation WHERE status='done'"),
            "files": one("SELECT COUNT(*) FROM attachment_interpretation WHERE status='done'"),
            "failures": one("SELECT COUNT(*) FROM job_failure"),
            "builds_done": one("SELECT COUNT(*) FROM build WHERE state='done'"),
        }
    finally:
        store.close()


def _run(root: Path, interrupt: str | None) -> tuple[dict[str, int], list[str]]:
    (root / "config").mkdir(parents=True)
    _seed(root / "data")
    server = Server(root)
    try:
        server.start()
        bid = int(server.post("/api/runs/sync", {"ai_now": True})["id"])
        if interrupt:
            server.wait(lambda: len(server.call_lines()) >= 3, "첫 호출들")
            # 일을 다 하기 전에 끊는다(메일·첨부마다 한 번씩, 모두 2×MAILS 호출).
            assert len(server.call_lines()) < 2 * MAILS
            if interrupt == "kill":
                server.stop()
                server.start()
            elif interrupt == "shutdown":
                server.post("/api/server/shutdown")
                assert server.proc is not None
                server.proc.wait(60)
                server.start()
            else:
                server.post(f"/api/builds/{bid}/pause", {})
                server.wait(lambda: server.build_state(bid) == "paused", "일시정지")
                server.post(f"/api/builds/{bid}/resume", {})
        server.wait(lambda: server.build_state(bid) == "done", "AI 정리 완료")
    finally:
        server.stop()
    return _results(root / "data"), server.call_lines()


@pytest.mark.parametrize("interrupt", ["kill", "shutdown", "pause"])
def test_ai_now_resumes_after_interruption(tmp_path: Path, interrupt: str) -> None:
    expected, _ = _run(tmp_path / "base", None)
    assert expected == {"mails": MAILS, "files": MAILS, "failures": 0, "builds_done": 1}
    got, calls = _run(tmp_path / interrupt, interrupt)
    assert got == expected
    repeated = sum(n - 1 for n in Counter(calls).values() if n > 1)
    assert repeated <= LANES, Counter(calls)
