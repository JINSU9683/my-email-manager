# ruff: noqa: S310, S311, S603, S607 - 시험 도구: 로컬 서버 호출·재현용 의사난수·taskkill
"""적재 스트레스 시험: 실제 서버를 따로 띄워 일시정지·재개·취소·강제 종료·사용 중 자동 일시중지를 반복한다.

시험 전용 데이터·설정 폴더(기본: 임시 폴더)만 쓰고 사용자의 적재 데이터는 건드리지 않는다.
출력과 결과 JSON에는 숫자·상태·예/아니오만 담고 메일 내용·제목·주소는 담지 않는다.

  uv run python scripts/stress_build.py --pst C:\\사본\\sample.pst
  uv run python scripts/stress_build.py --pst C:\\사본\\sample.pst --scenarios pause,kill
  uv run python scripts/stress_build.py --synthetic 50000 --scenarios latency --budget 3600
  uv run python scripts/stress_build.py --pst ... --with-interpretation   (해석 시간대를 지금으로 둔다)
  uv run python scripts/stress_build.py --pst ... --outlook   (사본 PST를 Outlook에 잠시 연결해 COM으로 적재)

합격 기준(docs/product-specs/initial-build-spec.md):
  일시정지·취소 요청 응답 0.5초 이내, 실제 멈춤 5초 이내,
  적재 중 조회 API 95%가 1초 이내·최대 3초 이내, 결과는 중단 없는 기준 실행과 같다.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import shutil
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from collections import defaultdict
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parents[1]
PAUSE_ACK_S, STOP_S, P95_S, MAX_S = 0.5, 5.0, 1.0, 3.0
RESTART_WINDOW_S = 20.0  # 강제 종료 뒤 이 시간 안의 조회는 "재시작 직후"로 따로 센다
TERMINAL = {"done", "failed", "cancelled"}


# ---------------------------------------------------------------- 서버 하위 프로세스


def serve_child(synthetic: int) -> None:
    """`_server` 하위 명령: 합성 메일함이면 Outlook 연결만 가짜로 바꾸고 나머지는 실제 구현으로 돈다."""
    import uvicorn

    from mailmgr.app.config import BIND_HOST, Settings
    from mailmgr.app.server import create_app

    if synthetic:
        sys.path.insert(0, str(ROOT / "tests"))
        from mailmgr.app.build import runs, sources, worker
        from perf.synthetic import SyntheticMailbox  # type: ignore[import-not-found]

        box = SyntheticMailbox(synthetic)

        class Session:
            def mailbox(self) -> Any:
                return box

            def close(self) -> None:
                pass

        for module in (runs, sources, worker):
            module.connect_outlook = lambda _launch: Session()  # type: ignore[attr-defined]
    settings = Settings.from_env()
    uvicorn.run(create_app(settings), host=BIND_HOST, port=settings.port, log_level="warning")


def seed_synthetic(data_dir: Path, config_dir: Path, count: int) -> None:
    sys.path.insert(0, str(ROOT / "tests"))
    from mailmgr.app.assembly import open_store
    from mailmgr.features.ingestion.com_job import register_outlook
    from perf.synthetic import INBOX, SyntheticMailbox

    store = open_store(data_dir, config_dir)
    try:
        with store.batch() as conn:
            register_outlook(conn, SyntheticMailbox(count), [INBOX])
    finally:
        store.close()


class Server:
    def __init__(self, work: Path, port: int, synthetic: int) -> None:
        self.work, self.port, self.synthetic = work, port, synthetic
        self.proc: subprocess.Popen[bytes] | None = None
        self.base = f"http://127.0.0.1:{port}/api"

    def start(self) -> float:
        env = dict(os.environ)
        env.update(
            MAILMGR_DATA_DIR=str(self.work / "data"),
            MAILMGR_CONFIG_DIR=str(self.work / "config"),
            MAILMGR_PORT=str(self.port),
        )
        log = (self.work / "server.out").open("ab")
        cmd = [sys.executable, str(Path(__file__).resolve()), "_server", "--synthetic", str(self.synthetic)]
        started = time.perf_counter()
        self.proc = subprocess.Popen(cmd, env=env, stdout=log, stderr=subprocess.STDOUT, cwd=ROOT)
        while time.perf_counter() - started < 180:
            if self.proc.poll() is not None:
                raise RuntimeError(
                    f"서버가 시작하지 못했다(종료 코드 {self.proc.returncode}). {self.work}\\server.out 확인"
                )
            try:
                with urllib.request.urlopen(self.base + "/health", timeout=2):
                    return time.perf_counter() - started
            except OSError:
                time.sleep(0.3)
        raise RuntimeError("서버가 3분 안에 응답하지 않았다")

    def kill(self) -> list[int]:
        """강제 종료(작업 관리자 끝내기와 같다). 정상 종료 처리를 거치지 않는다.

        서버 프로세스만 죽인다(/T 없음). 모델 프로세스는 Windows 작업 개체로 함께 끝나야 하므로,
        5초 뒤에도 살아 있는 자식 PID를 돌려준다(빈 목록이 정상).
        """
        if not (self.proc and self.proc.poll() is None):
            return []
        children = child_pids(self.proc.pid)
        subprocess.run(["taskkill", "/F", "/PID", str(self.proc.pid)], capture_output=True)
        self.proc.wait(30)
        deadline = time.perf_counter() + 5
        while (alive := [pid for pid in children if pid_alive(pid)]) and time.perf_counter() < deadline:
            time.sleep(0.2)
        for pid in alive:  # 남은 고아는 시험 뒤처리로 정리한다(결과에는 실패로 남긴다).
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True)
        return alive

    def stop(self) -> None:
        self.kill()


def child_pids(pid: int) -> list[int]:
    query = f"(Get-CimInstance Win32_Process -Filter 'ParentProcessId={pid}').ProcessId"
    out = subprocess.run(["powershell", "-NoProfile", "-Command", query], capture_output=True, text=True)
    return [int(x) for x in out.stdout.split() if x.isdigit()]


def pid_alive(pid: int) -> bool:
    import win32api
    import win32con
    import win32process

    try:
        handle = win32api.OpenProcess(win32con.PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    except win32api.error:
        return False
    try:
        return bool(win32process.GetExitCodeProcess(handle) == 259)  # STILL_ACTIVE
    finally:
        win32api.CloseHandle(handle)


# ---------------------------------------------------------------- HTTP와 측정


class Api:
    def __init__(self, base: str) -> None:
        self.base = base
        self.latency: dict[str, list[float]] = defaultdict(list)
        self.errors: dict[str, int] = defaultdict(int)
        self.lock = threading.Lock()

    def call(
        self, method: str, path: str, body: Any = None, *, label: str | None = None, timeout: float = 60
    ) -> Any:
        data = json.dumps(body).encode() if body is not None else (b"{}" if method == "POST" else None)
        request = urllib.request.Request(self.base + path, data=data, method=method)
        request.add_header("Content-Type", "application/json")
        started = time.perf_counter()
        key = label or f"{method} {path.split('?')[0]}"
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read()
            result: Any = json.loads(raw) if raw else None
            status = 200
        except urllib.error.HTTPError as exc:
            status, result = exc.code, {"detail": exc.read().decode("utf-8", "replace")[:300]}
        except OSError as exc:
            status, result = 0, {"detail": type(exc).__name__}
        elapsed = time.perf_counter() - started
        with self.lock:
            self.latency[key].append(elapsed)
            if status >= 500 or status == 0:
                self.errors[key] += 1
        if status >= 400 or status == 0:
            raise ApiError(status, result.get("detail") if isinstance(result, dict) else None, elapsed)
        return result


class ApiError(Exception):
    def __init__(self, status: int, detail: Any, elapsed: float) -> None:
        super().__init__(f"HTTP {status}: {detail}")
        self.status, self.detail, self.elapsed = status, detail, elapsed


def build_of(api: Api, bid: int) -> dict[str, Any] | None:
    current = api.call("GET", "/builds/current", label="poll /builds/current")
    return next((item for item in current["items"] if item["id"] == bid), None)


def progress(item: dict[str, Any]) -> int:
    return sum(int(step.get("progress_done") or 0) for step in item["steps"])


def running_step(item: dict[str, Any]) -> str:
    return next((s["kind"] for s in item["steps"] if s.get("state") == "running"), "-")


def wait_state(
    api: Api, bid: int, states: set[str], timeout: float, *, reason: str | None = None
) -> float | None:
    started = time.perf_counter()
    while time.perf_counter() - started < timeout:
        try:
            item = build_of(api, bid)
        except ApiError:
            item = None
        if item and item["state"] in states and (reason is None or item.get("pause_reason") == reason):
            return time.perf_counter() - started
        time.sleep(0.1)
    return None


class Probe(threading.Thread):
    """적재 동안 화면이 쓰는 조회를 주기적으로 보낸다. 사용 중 자동 일시중지를 일으키지 않는 조회만 쓴다."""

    def __init__(self, api: Api) -> None:
        super().__init__(daemon=True)
        self.api, self.halt = api, threading.Event()
        self.by_step: dict[str, list[float]] = defaultdict(list)
        self.pending: threading.Thread | None = None
        # 강제 종료 뒤 재시작 직후(모델 다시 불러오기 중)의 조회는 따로 센다. 시험은 수 초마다 재시작해
        # 실제 사용보다 재시작 직후 비율이 훨씬 높아 p95를 왜곡한다. 최대값 기준은 그대로 본다.
        self.after_restart_until = 0.0

    def label(self, name: str) -> str:
        return f"{name} (재시작 직후)" if time.perf_counter() < self.after_restart_until else name

    def run(self) -> None:
        last_hourly = time.perf_counter()
        while not self.halt.is_set():
            if time.perf_counter() - last_hourly > 20 and not (self.pending and self.pending.is_alive()):
                last_hourly = time.perf_counter()
                # 응답이 늦어도 다른 조회 측정이 멈추지 않게 따로 보낸다.
                self.pending = threading.Thread(target=self.hourly, daemon=True)
                self.pending.start()
            for path in ("/health", "/builds/current"):
                try:
                    started = time.perf_counter()
                    result = self.api.call("GET", path, label=self.label(f"probe {path}"), timeout=30)
                    if path == "/builds/current" and result.get("current"):
                        self.by_step[running_step(result["current"])].append(time.perf_counter() - started)
                except ApiError:
                    pass
            self.halt.wait(0.5)

    def hourly(self) -> None:
        """작업 스케줄러의 1시간 실행 요청: 진행 중 빌드가 있으면 건너뜀 기록만 하고 바로 답해야 한다."""
        try:
            current = self.api.call("GET", "/builds/current", label=self.label("probe /builds/current"))
            if current.get("current") and current["current"]["state"] == "running":
                self.api.call(
                    "POST", "/runs/hourly", label=self.label("probe POST /runs/hourly"), timeout=1800
                )
        except ApiError:
            pass


# ---------------------------------------------------------------- 결과 스냅숏(숫자만)


SNAPSHOT_QUERIES = {
    "mails": "SELECT COUNT(*) FROM mail",
    "original_mails": "SELECT COUNT(*) FROM mail WHERE is_restored=0",
    "duplicate_message_ids": "SELECT COUNT(*)-COUNT(DISTINCT internet_message_id) FROM mail"
    " WHERE internet_message_id IS NOT NULL AND is_restored=0",
    "mail_bodies": "SELECT COUNT(*) FROM mail_body",
    "triage_results": "SELECT COUNT(*) FROM triage_result",
    "attachment_texts": "SELECT COUNT(*) FROM attachment_text",
    "index_sources": "SELECT COUNT(*) FROM index_source",
    "index_chunks": "SELECT COUNT(*) FROM index_chunk",
    "threads": "SELECT COUNT(*) FROM thread",
    "raw_objects": "SELECT COUNT(*) FROM raw_object",
    "unresolved_failures": "SELECT COUNT(*) FROM job_failure WHERE resolved=0",
}


def snapshot(data_dir: Path) -> dict[str, Any]:
    sys.path.insert(0, str(ROOT / "src"))
    from mailmgr.app.build.waves import pending_pipeline_count

    conn = sqlite3.connect(f"file:{data_dir / 'mail.db'}?mode=ro", uri=True)
    result: dict[str, Any] = {}
    try:
        for name, query in SNAPSHOT_QUERIES.items():
            try:
                result[name] = conn.execute(query).fetchone()[0]
            except sqlite3.Error as exc:
                result[name] = f"오류 {type(exc).__name__}"
        result["pending_pipeline"] = pending_pipeline_count(conn)
        try:
            result["triage_states"] = dict(
                conn.execute("SELECT state, COUNT(*) FROM triage_result GROUP BY state")
            )
        except sqlite3.Error:
            result["triage_states"] = None
        try:
            result["llm_runs_by_stage"] = dict(
                conn.execute("SELECT stage, COUNT(*) FROM ai_run GROUP BY stage")
            )
        except sqlite3.Error:
            result["llm_runs_by_stage"] = None
    finally:
        conn.close()
    return result


# Windows asyncio(Proactor)가 클라이언트 연결이 끊길 때 남기는 기록. 시험 도구가 서버를 죽이거나 요청을
# 끊을 때 나며 앱 결함이 아니다.
BENIGN_TRACEBACK = "_call_connection_lost"


def _tracebacks(text: str) -> int:
    blocks = text.split("Traceback (most recent call last):")[1:]
    return sum(BENIGN_TRACEBACK not in block[:800] for block in blocks)


def server_exceptions(work: Path) -> int:
    count = 0
    for path in (work / "data" / "logs").glob("*.log*"):
        text = path.read_text(encoding="utf-8", errors="replace")
        count += text.count('"level": "ERROR"') + _tracebacks(text)
    out = work / "server.out"
    if out.exists():
        count += _tracebacks(out.read_text(encoding="utf-8", errors="replace"))
    return count


# ---------------------------------------------------------------- 시나리오


class Run:
    """한 시나리오: 새 시험 폴더·새 서버로 초기 적재 → 구축 완료 → 지금 동기화를 끝까지 돈다."""

    def __init__(self, args: argparse.Namespace, name: str) -> None:
        self.args, self.name = args, name
        self.work = Path(tempfile.mkdtemp(prefix=f"mailmgr-stress-{name}-", dir=args.work_root))
        (self.work / "data").mkdir()
        shutil.copytree(args.config_dir, self.work / "config", ignore=shutil.ignore_patterns("config.lock"))
        if args.synthetic:
            seed_synthetic(self.work / "data", self.work / "config", args.synthetic)
        self.server = Server(self.work, args.port, args.synthetic)
        self.api = Api(self.server.base)
        self.events: list[dict[str, Any]] = []
        self.probe: Probe | None = None
        self.restarts: list[float] = []
        self.kills_by_step: dict[str, int] = defaultdict(int)

    def note(self, **event: Any) -> None:
        event["t"] = round(time.perf_counter() - self.t0, 2)
        self.events.append(event)
        shown = {k: v for k, v in event.items() if k != "t"}
        print(f"  [{self.name} {event['t']:7.1f}s] {shown}", flush=True)

    def setup(self) -> None:
        self.t0 = time.perf_counter()
        self.server.start()
        self.probe = Probe(self.api)
        self.probe.start()
        if not self.args.with_interpretation:
            # 해석은 시간대 밖으로 둔다: 로컬 LLM 해석 수와 시간이 실행마다 달라 비교를 흐리기 때문이다.
            later = datetime.now() + timedelta(hours=3)
            end = later + timedelta(hours=1)
            self.api.call(
                "POST",
                "/settings/interpretation-window",
                {"start": later.strftime("%H:%M"), "end": end.strftime("%H:%M")},
            )
        else:
            now = datetime.now()
            self.api.call(
                "POST",
                "/settings/interpretation-window",
                {
                    "start": (now - timedelta(minutes=5)).strftime("%H:%M"),
                    "end": (now + timedelta(hours=6)).strftime("%H:%M"),
                },
            )
        self.api.call("POST", "/embedding/select", {"model": self.args.embedding}, timeout=600)
        test = self.api.call("POST", "/llm/endpoints/ollama/test", {"model": self.args.model}, timeout=300)
        if not test.get("ok"):
            raise RuntimeError("로컬 Ollama 연결 시험 실패: Ollama가 켜져 있는지 확인하세요")
        if self.args.gpu_required is not None:
            # 작은 GPU에서는 추정 필요량(파일 크기×1.2)이 빈 메모리보다 커서 판정이 시작하지 못한다(발견 1).
            for item in self.api.call("GET", "/settings/gpu")["items"]:
                if item["model"] != self.args.embedding:
                    body = {"model": item["model"], "required_gb": self.args.gpu_required}
                    self.api.call("POST", "/settings/gpu", body)
        if self.args.pst:
            copy = self.work / "source.pst"
            shutil.copy2(self.args.pst, copy)
            if self.args.outlook:
                folders = self.attach_outlook(copy)
                self.api.call("POST", "/sources/outlook", {"folders": folders}, timeout=300)
                return
            items = self.api.call("POST", "/sources/pst", {"paths": [str(copy)]}, timeout=300)["items"]
            if not any("id" in item for item in items):
                raise RuntimeError("PST를 등록하지 못했다")

    def attach_outlook(self, copy: Path) -> list[dict[str, str]]:
        """사본 PST만 Outlook에 잠시 연결하고 그 안의 메일 폴더를 돌려준다(사용자 메일함은 읽지 않는다)."""
        from mailmgr.core.outlook import OutlookSession, com_retry

        self.outlook = OutlookSession.launch()
        ns = self.outlook.namespace
        com_retry(lambda: ns.AddStore(str(copy)))
        self.outlook_pst = str(copy).lower()
        store = next(s for s in ns.Stores if (s.FilePath or "").lower() == self.outlook_pst)
        folders: list[dict[str, str]] = []

        def walk(folder: Any) -> None:
            if int(folder.DefaultItemType) == 0 and int(folder.Items.Count) > 0:
                folders.append(
                    {
                        "entry_id": str(folder.EntryID),
                        "store_id": str(store.StoreID),
                        "path": str(folder.FolderPath),
                    }
                )
            for child in folder.Folders:
                walk(child)

        walk(store.GetRootFolder())
        if not folders:
            raise RuntimeError("연결한 사본 PST에 메일 폴더가 없다")
        self.note(event="outlook_attached", folders=len(folders))
        return folders

    def detach_outlook(self) -> None:
        session = self.__dict__.pop("outlook", None)
        if session is None:
            return
        from mailmgr.core.outlook import com_retry

        def remove(ns: Any, root: Any) -> None:
            com_retry(lambda: ns.RemoveStore(root))

        try:
            ns: Any = session.namespace
            for store in ns.Stores:
                if (store.FilePath or "").lower() == self.outlook_pst:
                    remove(ns, store.GetRootFolder())
            store = ns = None  # COM 참조를 놓아야 Outlook이 종료된다
        finally:
            session.close()  # 도구가 띄운 Outlook이면 닫는다(ADR-0004)

    def start_initial(self) -> int:
        return int(self.api.call("POST", "/builds", {"kind": "initial"})["id"])

    def start_sync(self) -> int:
        self.api.call("POST", "/setup/complete", {})
        result = self.api.call("POST", "/runs/sync")
        return int(result["id"])

    def drive(self, bid: int, storm: Callable[[int], None] | None, budget: float) -> str:
        """빌드를 끝까지 지켜본다. storm은 진행 중일 때 무작위 간격으로 부른다(60초 진척 없음=멈춤)."""
        started = time.perf_counter()
        last_progress, last_change = -1, time.perf_counter()
        next_storm = time.perf_counter() + random.uniform(*self.args.interval)
        while time.perf_counter() - started < budget:
            try:
                item = build_of(self.api, bid)
            except ApiError:
                item = None
            if item is None:
                time.sleep(0.5)
                continue
            if item["state"] in TERMINAL:
                if item["state"] != "done":
                    self.note(
                        event="build_end", build=bid, state=item["state"], error=bool(item.get("error"))
                    )
                return str(item["state"])
            value = progress(item)
            if value != last_progress:
                last_progress, last_change = value, time.perf_counter()
            elif item["state"] == "running" and time.perf_counter() - last_change > 60:
                self.note(event="stuck", build=bid, step=running_step(item), progress=value)
                last_change = time.perf_counter()
            if item["state"] == "paused" and item.get("pause_reason") == "gpu_busy":
                self.note(event="gpu_busy_paused", build=bid, step=running_step(item))
                return "gpu_busy"
            if item["state"] == "paused" and item.get("pause_reason") != "user_active":
                # 시나리오가 남긴 일시정지가 아니면(예: 재시작 뒤 paused) 재개한다.
                self.note(event="unexpected_paused", build=bid, reason=item.get("pause_reason"))
                self.safe("POST", f"/builds/{bid}/resume")
            if storm and item["state"] == "running" and time.perf_counter() >= next_storm:
                storm(bid)
                next_storm = time.perf_counter() + random.uniform(*self.args.interval)
            time.sleep(0.25)
        self.note(event="budget_exceeded", build=bid)
        return "timeout"

    def safe(self, method: str, path: str, body: Any = None) -> tuple[int, float]:
        for attempt in (1, 2):
            started = time.perf_counter()
            try:
                self.api.call(method, path, body, label=f"action {path.split('/')[-1]}")
                return 200, time.perf_counter() - started
            except ApiError as exc:
                if exc.status != 0:
                    return exc.status, exc.elapsed
                # 서버에 닿지 않은 요청(소켓 오류 등)은 서버 응답이 아니다. 기록하고 한 번 다시 보낸다.
                self.note(event="request_error", path=path, detail=exc.detail, attempt=attempt)
                time.sleep(0.2)
        return 0, 0.0

    # ---- 폭풍(storm) 동작

    def pause_resume(self, bid: int) -> None:
        item = build_of(self.api, bid) or {}
        status, ack = self.safe("POST", f"/builds/{bid}/pause")
        stop = wait_state(self.api, bid, {"paused", *TERMINAL}, 120) if status == 200 else None
        self.note(
            event="pause",
            step=running_step(item),
            status=status,
            ack_s=round(ack, 3),
            stop_s=None if stop is None else round(stop, 2),
        )
        time.sleep(random.uniform(0.5, 3))
        status, ack = self.safe("POST", f"/builds/{bid}/resume")
        back = wait_state(self.api, bid, {"running", *TERMINAL}, 60)
        self.note(
            event="resume",
            status=status,
            ack_s=round(ack, 3),
            running_s=None if back is None else round(back, 2),
        )

    def kill_restart(self, bid: int) -> None:
        item = build_of(self.api, bid) or {}
        step = running_step(item)
        # 단계마다 정해진 횟수만 죽인다. 수 초 간격으로 끝없이 죽이면 재시작 뒤 모델 불러오기(10초 넘게)가
        # 끝나기 전에 또 죽어 진척이 없다(실제 사용에서 일어나지 않는 조건).
        if self.kills_by_step[step] >= self.args.kills_per_step:
            return
        self.kills_by_step[step] += 1
        orphans = self.server.kill()
        if orphans:
            self.note(event="orphan_model_process", step=step, count=len(orphans))
        startup = self.server.start()
        self.restarts.append(startup)
        if self.probe:
            self.probe.after_restart_until = time.perf_counter() + RESTART_WINDOW_S
        state = (build_of(self.api, bid) or {}).get("state")
        self.note(
            event="kill_restart", step=running_step(item), startup_s=round(startup, 2), state_after=state
        )

    def rapid_clicks(self, bid: int) -> None:
        codes = []
        for path in ("pause", "resume", "pause", "pause", "resume", "resume", "pause", "resume"):
            codes.append(self.safe("POST", f"/builds/{bid}/{path}")[0])
            time.sleep(0.05)
        settled = wait_state(self.api, bid, {"running", *TERMINAL}, 30)
        if settled is None:
            # 마지막이 재개였으니 일시정지로 남으면 다시 재개해 본다.
            item = build_of(self.api, bid) or {}
            self.note(event="clicks_left_state", state=item.get("state"), reason=item.get("pause_reason"))
            self.safe("POST", f"/builds/{bid}/resume")
        self.note(event="rapid_clicks", codes=codes, settled_s=None if settled is None else round(settled, 2))

    def activity(self, bid: int) -> None:
        item = build_of(self.api, bid) or {}
        first = self.timed("GET", "/mailbox?limit=20", "activity mailbox")
        stop = wait_state(self.api, bid, {"paused", *TERMINAL}, 120)
        mails = self.timed("GET", "/mailbox?limit=50", "activity mailbox(paused)")
        started = time.perf_counter()
        keyword_only: bool | None = None
        try:
            found = self.api.call(
                "POST", "/search", {"question": "점검 결과"}, label="activity search", timeout=60
            )
            search: float | None = round(time.perf_counter() - started, 3)
            # 모델 프로세스 준비 전에는 키워드 결과만 온다(검색 명세). 오류가 아니므로 따로 센다.
            keyword_only = bool((found.get("skipped") or {}).get("vector"))
        except ApiError as exc:
            search = -float(exc.status or 1)
        opened = None
        try:
            items = (
                self.api.call("GET", "/mailbox?view=mail&limit=5", label="activity mailbox(paused)").get(
                    "items"
                )
                or []
            )
            if items and items[0].get("id") is not None:
                opened = self.timed("GET", f"/mails/{items[0]['id']}", "activity open mail")
        except (ApiError, AttributeError):
            pass
        status, ack = self.safe("POST", "/builds/resume-now")
        back = wait_state(self.api, bid, {"running", *TERMINAL}, 60)
        self.note(
            event="activity",
            step=running_step(item),
            first_mailbox_s=first,
            stop_s=None if stop is None else round(stop, 2),
            mailbox_s=mails,
            search_s=search,
            keyword_only=keyword_only,
            open_s=opened,
            resume_status=status,
            resume_ack_s=round(ack, 3),
            running_s=None if back is None else round(back, 2),
        )

    def timed(self, method: str, path: str, label: str, body: Any = None) -> float | None:
        started = time.perf_counter()
        try:
            self.api.call(method, path, body, label=label, timeout=60)
        except ApiError as exc:
            return -float(exc.status or 1)
        return round(time.perf_counter() - started, 3)

    def cancel(self, bid: int) -> None:
        item = build_of(self.api, bid) or {}
        status, ack = self.safe("POST", f"/builds/{bid}/cancel")
        stop = wait_state(self.api, bid, {"cancelled", "done", "failed"}, 120) if status == 200 else None
        after = (build_of(self.api, bid) or {}).get("state")
        resume_status, _ = self.safe("POST", f"/builds/{bid}/resume")
        self.note(
            event="cancel",
            step=running_step(item),
            status=status,
            ack_s=round(ack, 3),
            stop_s=None if stop is None else round(stop, 2),
            state=after,
            resume_after_cancel=resume_status,
        )

    def finish(self) -> dict[str, Any]:
        if self.probe:
            self.probe.halt.set()
            self.probe.join(5)
        self.server.stop()
        snap = snapshot(self.work / "data")
        lat = {}
        for key, values in sorted(self.api.latency.items()):
            ordered = sorted(values)
            lat[key] = {
                "n": len(values),
                "p50": round(statistics.median(ordered), 3),
                "p95": round(ordered[max(0, int(len(ordered) * 0.95) - 1)], 3),
                "max": round(ordered[-1], 3),
                "errors": self.api.errors.get(key, 0),
            }
        by_step = {}
        if self.probe:
            for step, values in self.probe.by_step.items():
                ordered = sorted(values)
                by_step[step] = {
                    "n": len(values),
                    "p95": round(ordered[max(0, int(len(ordered) * 0.95) - 1)], 3),
                    "max": round(ordered[-1], 3),
                }
        return {
            "scenario": self.name,
            "work": str(self.work),
            "seconds": round(time.perf_counter() - self.t0, 1),
            "events": self.events,
            "latency": lat,
            "probe_by_step": by_step,
            "restarts_s": [round(x, 2) for x in self.restarts],
            "server_exceptions": server_exceptions(self.work),
            "snapshot": snap,
        }


def scenario(args: argparse.Namespace, name: str) -> dict[str, Any]:
    print(f"\n=== {name} ===", flush=True)
    run = Run(args, name)
    try:
        return _scenario(args, name, run)
    finally:
        run.detach_outlook()  # 서버를 끝낸 뒤 사본 PST 연결을 끊는다


def _scenario(args: argparse.Namespace, name: str, run: Run) -> dict[str, Any]:
    outcome: dict[str, str] = {}
    try:
        run.setup()
        storms: dict[str, Callable[[int], None] | None] = {
            "baseline": None,
            "pause": run.pause_resume,
            "kill": run.kill_restart,
            "clicks": run.rapid_clicks,
            "activity": run.activity,
            "mixed": lambda bid: random.choice(
                [run.pause_resume, run.kill_restart, run.rapid_clicks, run.activity]
            )(bid),
            # 대용량 메일함에서 적재 중 메일함·메일 열기·검색 첫 응답과 자동 일시중지를 잰다.
            "latency": run.activity,
            "cancel": None,
        }
        storm = storms[name]
        bid = run.start_initial()
        if name == "cancel":
            # 초기 적재 첫 물결 중간에 취소 → 동기화가 남은 메일을 끝까지 처리하는지 본다.
            time.sleep(random.uniform(*args.interval))
            run.cancel(bid)
            outcome["initial"] = str((build_of(run.api, bid) or {}).get("state"))
            # 초기 적재가 usable 전에 취소되면 다시 시작한다.
            setup = run.api.call("GET", "/setup")
            if setup["current_step"] < 6:
                bid = run.start_initial()
                outcome["initial_retry"] = run.drive(bid, None, args.budget)
        else:
            outcome["initial"] = run.drive(bid, storm, args.budget)
        if name == "latency":
            return run.finish() | {"outcome": outcome}
        sync = run.start_sync()
        if name == "cancel":
            time.sleep(random.uniform(*args.interval))
            item = build_of(run.api, sync) or {}
            if item.get("state") not in TERMINAL:
                run.safe("POST", f"/builds/{sync}/pause")
                wait_state(run.api, sync, {"paused", *TERMINAL}, 120)
                run.cancel(sync)  # 일시정지 상태에서 취소
            outcome["sync_cancelled"] = str((build_of(run.api, sync) or {}).get("state"))
            sync = run.start_sync()
        outcome["sync"] = run.drive(sync, storm, args.budget)
    except Exception as exc:  # 시나리오 하나가 실패해도 결과는 남긴다
        outcome["error"] = f"{type(exc).__name__}: {exc}"[:300]
        print(f"  !! {outcome['error']}", flush=True)
    return run.finish() | {"outcome": outcome}


# ---------------------------------------------------------------- 판정


def verdict(results: list[dict[str, Any]]) -> list[str]:
    lines = []
    base = next((r for r in results if r["scenario"] == "baseline"), None)
    compare = (
        "mails",
        "original_mails",
        "mail_bodies",
        "triage_results",
        "attachment_texts",
        "index_sources",
        "index_chunks",
        "threads",
        "raw_objects",
    )
    for r in results:
        name = r["scenario"]
        fails = []
        if r["outcome"].get("error"):
            fails.append("시나리오 오류")
        for key in ("initial", "sync", "initial_retry"):
            if name == "cancel" and key == "initial" and r["outcome"].get(key) == "cancelled":
                continue  # 첫 물결 중간에 일부러 취소했다
            if r["outcome"].get(key) not in (None, "done"):
                fails.append(f"{key}={r['outcome'][key]}")
        pauses = [e for e in r["events"] if e["event"] in {"pause", "cancel", "activity"}]
        acks = [e.get("ack_s") for e in pauses if e.get("ack_s") is not None]
        # 요청이 서버에 닿지 않은 경우(status 0)는 멈춤 시간이 아니라 아래 연결 오류로 따로 센다.
        stops = [e.get("stop_s") for e in pauses if e.get("status") != 0]
        slow_ack = [a for a in acks if a > PAUSE_ACK_S]
        slow_stop = [s for s in stops if s is None or s > STOP_S]
        if slow_ack:
            fails.append(f"요청 응답 0.5초 초과 {len(slow_ack)}/{len(acks)}(최대 {max(slow_ack):.2f}초)")
        if slow_stop:
            worst = max((s for s in slow_stop if s is not None), default=None)
            fails.append(
                f"멈춤 5초 초과 {len(slow_stop)}/{len(stops)}"
                + (f"(최대 {worst:.1f}초)" if worst else "")
                + (" · 2분 안에 안 멈춤 있음" if None in slow_stop else "")
            )
        if keyword := sum(1 for e in r["events"] if e.get("keyword_only")):
            searches = sum(1 for e in r["events"] if e["event"] == "activity")
            lines.append(f"{name}: (참고) 모델 준비 전 키워드 결과만 보인 검색 {keyword}/{searches}번")
        if orphans := sum(e.get("count", 0) for e in r["events"] if e["event"] == "orphan_model_process"):
            fails.append(f"서버 강제 종료 뒤 남은 모델 프로세스 {orphans}개")
        if any(e["event"] == "gpu_busy_paused" for e in r["events"]):
            fails.append("GPU 대기로 자동 일시정지(gpu_busy)")
        keys = ["probe /health", "probe /builds/current", "probe POST /runs/hourly"]
        keys += [k for k in r["latency"] if k.startswith(("activity ", "action "))]
        for key in keys:
            stat = r["latency"].get(key)
            if stat and (stat["p95"] > P95_S or stat["max"] > MAX_S):
                fails.append(f"{key} p95 {stat['p95']}초 · 최대 {stat['max']}초")
        for key, stat in r["latency"].items():
            if key.endswith("(재시작 직후)"):
                note = f"{name}: (참고) {key} n={stat['n']} p95 {stat['p95']}초 · 최대 {stat['max']}초"
                lines.append(note)
                if stat["max"] > MAX_S:
                    fails.append(f"{key} 최대 {stat['max']}초")
        if any(e["event"] == "stuck" for e in r["events"]):
            fails.append("진척 없이 60초 이상 running")
        snap = r["snapshot"]
        if name not in {"latency"}:
            if snap.get("pending_pipeline"):
                fails.append(f"끝나지 않은 메일 {snap['pending_pipeline']}통")
            if snap.get("duplicate_message_ids"):
                fails.append(f"중복 메일 {snap['duplicate_message_ids']}")
            if base and r is not base:
                diff = {
                    k: (base["snapshot"].get(k), snap.get(k))
                    for k in compare
                    if base["snapshot"].get(k) != snap.get(k)
                }
                # 로컬 LLM 판정은 같은 입력에도 1~2통 달라질 수 있다. 제외된 메일은 색인하지 않으므로
                # 제외 수 차이만큼의 색인 원천·조각 차이는 적재 결함이 아니라 판정 차이로 따로 적는다.
                excluded = snap.get("triage_states", {}).get("excluded", 0) - base["snapshot"].get(
                    "triage_states", {}
                ).get("excluded", 0)
                if excluded and all(
                    k in {"index_sources", "index_chunks"} and new - old == -excluded
                    for k, (old, new) in diff.items()
                ):
                    lines.append(f"{name}: (참고) LLM 판정 차이: 제외 {excluded:+d}통, 색인 수 차이")
                    diff = {}
                if diff:
                    fails.append(f"기준 실행과 다름 {diff}")
        request_errors = [e for e in r["events"] if e["event"] == "request_error"]
        if request_errors:
            failed = sum(e.get("status") == 0 for e in pauses)
            lines.append(
                f"{name}: (참고) 서버에 닿지 않은 요청 {len(request_errors)}번"
                f"({request_errors[0].get('detail')}), 다시 보내도 실패 {failed}번"
            )
            if failed:
                fails.append(f"요청 연결 실패 {failed}번")
        if r["server_exceptions"]:
            fails.append(f"서버 예외 {r['server_exceptions']}건")
        lines.append(
            f"{name}: {'통과' if not fails else '실패'}" + ("" if not fails else " - " + "; ".join(fails))
        )
    return lines


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1] == "_server":
        parser = argparse.ArgumentParser()
        parser.add_argument("_server")
        parser.add_argument("--synthetic", type=int, default=0)
        serve_child(parser.parse_args().synthetic)
        return
    from mailmgr.core.config import default_config_dir

    parser = argparse.ArgumentParser(description="적재 스트레스 시험(숫자만 출력)")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--pst", type=Path, help="사본 PST 경로(원본은 읽기만 하고 시험 폴더로 복사해 쓴다)")
    source.add_argument("--synthetic", type=int, default=0, help="합성 메일 수(응답 속도 측정용)")
    parser.add_argument("--scenarios", default="baseline,pause,kill,clicks,activity,cancel,mixed")
    parser.add_argument("--config-dir", type=Path, default=default_config_dir(), help="복사해 쓸 설정 폴더")
    parser.add_argument("--work-root", type=Path, default=None, help="시험 폴더를 만들 곳(기본: 임시 폴더)")
    parser.add_argument("--embedding", default="nlpai-lab/KURE-v3")
    parser.add_argument("--model", default="gemma4:e4b", help="연결 시험에 쓸 로컬 Ollama 모델")
    parser.add_argument(
        "--gpu-required", type=float, default=None, help="Ollama 모델 GPU 필요량(GB)을 미리 저장한다"
    )
    parser.add_argument("--port", type=int, default=8799)
    parser.add_argument(
        "--interval", type=float, nargs=2, default=(3.0, 12.0), help="동작 사이 무작위 간격(초)"
    )
    parser.add_argument("--budget", type=float, default=3600, help="빌드 하나의 최대 시간(초)")
    parser.add_argument("--with-interpretation", action="store_true")
    parser.add_argument(
        "--outlook", action="store_true", help="사본 PST를 Outlook에 잠시 연결해 COM으로 적재한다(--pst 필요)"
    )
    parser.add_argument("--seed", type=int, default=20261113)
    parser.add_argument("--kills-per-step", type=int, default=3, help="단계마다 강제 종료 최대 횟수")
    parser.add_argument("--keep", action="store_true", help="시험 폴더를 지우지 않는다")
    parser.add_argument("--result", type=Path, default=None, help="결과 JSON 경로")
    parser.add_argument("--baseline-json", type=Path, default=None, help="기준 실행이 든 이전 결과 JSON")
    args = parser.parse_args()
    args.synthetic = args.synthetic or 0
    random.seed(args.seed)
    if args.pst and not args.pst.is_file():
        parser.error("PST 파일이 없습니다")
    if args.outlook and not args.pst:
        parser.error("--outlook에는 --pst가 필요합니다")
    path = args.result or Path(tempfile.gettempdir()) / f"mailmgr-stress-{datetime.now():%Y%m%d-%H%M%S}.json"
    results: list[dict[str, Any]] = []
    if args.baseline_json:
        # 앞서 끝난 기준 실행을 재사용한다(시나리오를 나눠 돌릴 때).
        previous = json.loads(args.baseline_json.read_text(encoding="utf-8"))
        results = [r for r in previous if r["scenario"] == "baseline"]
    for name in (n.strip() for n in args.scenarios.split(",")):
        if name:
            results.append(scenario(args, name))
            # 시나리오마다 저장해 중간에 멈춰도 끝난 결과는 남긴다.
            path.write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")
    print("\n==================== 판정 ====================")
    for line in verdict(results):
        print(line)
    print(f"\n결과 JSON: {path}")
    if not args.keep:
        for r in results:
            if r["scenario"] != "baseline" or not args.baseline_json:
                shutil.rmtree(r["work"], ignore_errors=True)


if __name__ == "__main__":
    main()
