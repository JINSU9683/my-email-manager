# ruff: noqa: S310, S607, S608 - 진단 도구: 로컬 서버 GET·nvidia-smi·서버와 같은 고정 SQL
"""웹 화면 지연·먹통 진단(읽기 전용). 서버를 켠 채로 돌려도 된다.

DB는 읽기 전용(mode=ro)으로만 열고 마이그레이션·쓰기를 하지 않는다. 서버에는 부작용 없는 GET만 보낸다
(메일함·검색처럼 적재를 자동 일시중지시키는 요청과 쓰기를 하는 판단함 요청은 보내지 않는다).
출력에는 숫자·시각·API 경로·이벤트 이름만 담고 메일 제목·본문·주소·이름·예외 문구는 담지 않는다.

  uv run python scripts/diag_web_hang.py
  uv run python scripts/diag_web_hang.py --watch 300      (5분 동안 서버 응답 멈춤을 지켜본다)
  uv run python scripts/diag_web_hang.py --data-dir D:\\MailData --no-http

결과는 화면에 찍고 같은 내용을 데이터 폴더의 logs\\diag_web_hang_<시각>.txt로 저장한다.
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import platform
import sqlite3
import statistics
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections import Counter, defaultdict
from collections.abc import Callable
from datetime import datetime
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from mailmgr import __version__
from mailmgr.app.assembly import MIGRATIONS
from mailmgr.app.build.api import build_status, office_pending, recent_build_errors, stage_progress
from mailmgr.app.build.waves import _scope, pending_pipeline_count
from mailmgr.app.config import Settings
from mailmgr.app.interpretation import backlog
from mailmgr.app.mailbox import MailboxQuery
from mailmgr.core.config import config_store
from mailmgr.core.config.start_date import load_cutoff
from mailmgr.core.store.db import DB_FILE, connect
from mailmgr.core.store.quote_links import eligible_since
from mailmgr.features.attachments.office import office_pending as waves_office_pending
from mailmgr.features.attachments.service import extraction_pending
from mailmgr.features.ingestion.normalize import normalization_pending
from mailmgr.features.ingestion.okf import rendering_cleanup, rendering_pending
from mailmgr.features.interpretation.recent import pending_mails
from mailmgr.features.interpretation.service import mail_input
from mailmgr.features.interpretation.thread_cards import pending_threads, thread_input
from mailmgr.features.search.service import indexing_cleanup, indexing_pending
from mailmgr.features.triage.mailbox import owner_identity
from mailmgr.features.triage.service import current_state, triage_pending
from mailmgr.features.viewer.mailbox import MailboxFilter

LINES: list[str] = []
STALL_MS = 500  # 이보다 오래 걸린 응답은 "멈춤"으로 센다
LOOP_PROBE = "/api/settings/interpretation-parallel"  # DB를 읽지 않는 async 라우트: 이벤트 루프 응답성만 본다
RARE = {
    "model_process_lost",
    "model_start_failed",
    "build_exception",
    "build_thread_exception",
    "job_exception",
    "request_exception",
    "server_lifespan_exception",
    "server_starting",
    "server_stopped",
}


def say(text: str = "") -> None:
    print(text, flush=True)
    LINES.append(text)


def ms(values: list[float]) -> str:
    if not values:
        return "-"
    ordered = sorted(values)
    p95 = ordered[min(len(ordered) - 1, round(0.95 * (len(ordered) - 1)))]
    return f"중앙 {statistics.median(ordered):.0f}ms · p95 {p95:.0f}ms · 최대 {ordered[-1]:.0f}ms"


def measure(name: str, action: Callable[[], object], repeat: int = 3) -> float | None:
    times: list[float] = []
    try:
        for _ in range(repeat):
            started = time.perf_counter()
            action()
            times.append((time.perf_counter() - started) * 1000)
    except sqlite3.Error as exc:  # SQLite 문구는 표·열 이름·잠금 상태뿐이라 함께 남긴다.
        say(f"  {name}: 실패({type(exc).__name__}: {str(exc)[:80]})")
        return None
    except Exception as exc:  # 진단은 이어 간다. 다른 예외 문구는 메일 내용을 담을 수 있어 종류만 남긴다.
        say(f"  {name}: 실패({type(exc).__name__})")
        return None
    say(f"  {name}: 중앙 {statistics.median(times):.0f}ms · 최대 {max(times):.0f}ms")
    return statistics.median(times)


# ---------------------------------------------------------------- 1. 환경


class _Memory(ctypes.Structure):
    _fields_ = (
        ("dwLength", ctypes.c_ulong),
        ("dwMemoryLoad", ctypes.c_ulong),
        ("ullTotalPhys", ctypes.c_ulonglong),
        ("ullAvailPhys", ctypes.c_ulonglong),
        ("ullTotalPageFile", ctypes.c_ulonglong),
        ("ullAvailPageFile", ctypes.c_ulonglong),
        ("ullTotalVirtual", ctypes.c_ulonglong),
        ("ullAvailVirtual", ctypes.c_ulonglong),
        ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
    )


def environment(data_dir: Path) -> None:
    say("[1] 환경")
    say(f"  mailmgr {__version__} · Python {platform.python_version()} · {platform.platform(terse=True)}")
    say(f"  CPU 논리 코어 {os.cpu_count()}")
    if sys.platform == "win32":
        memory = _Memory()
        memory.dwLength = ctypes.sizeof(_Memory)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(memory)):
            total, free = memory.ullTotalPhys / 1024**3, memory.ullAvailPhys / 1024**3
            say(f"  메모리 전체 {total:.1f}GB · 남은 {free:.1f}GB · 사용률 {memory.dwMemoryLoad}%")
    try:
        gpu = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,memory.total,memory.used", "--format=csv,noheader"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        say(f"  GPU {gpu.stdout.strip() or '없음'}")
    except (OSError, subprocess.TimeoutExpired):
        say("  GPU 확인 불가(nvidia-smi 없음)")
    sizes = []
    for name in ("mail.db", "mail.db-wal", "chat.db", "chat.db-wal", "eval.db"):
        path = data_dir / name
        if path.exists():
            sizes.append(f"{name} {path.stat().st_size / 1024**2:.1f}MB")
    say("  " + (" · ".join(sizes) or "DB 파일 없음"))


# ---------------------------------------------------------------- 2. 표 크기


def table_sizes(conn: sqlite3.Connection) -> None:
    say("[2] 표 크기")
    week = "strftime('%Y-%m-%dT%H:%M:%SZ','now','-7 days')"
    queries = {
        "메일(전체/실제/복원)": "SELECT COUNT(*),COALESCE(SUM(is_restored=0),0),"
        "COALESCE(SUM(is_restored=1),0) FROM mail",
        "스레드": "SELECT COUNT(*) FROM thread",
        "빌드(전체/최근7일)": f"SELECT COUNT(*),COALESCE(SUM(created_at>={week}),0) FROM build",
        "빌드 상태": "SELECT group_concat(state||' '||n,', ') FROM"
        " (SELECT state,COUNT(*) n FROM build GROUP BY state)",
        "빌드 종류": "SELECT group_concat(kind||' '||n,', ') FROM"
        " (SELECT kind,COUNT(*) n FROM build GROUP BY kind)",
        "빌드 단계": "SELECT COUNT(*) FROM build_step",
        "작업": "SELECT COUNT(*) FROM job",
        "작업 실패(전체/미해결)": "SELECT COUNT(*),COALESCE(SUM(resolved=0),0) FROM job_failure",
        "사건(event)": "SELECT COUNT(*) FROM event",
        "첨부/첨부 텍스트": "SELECT (SELECT COUNT(*) FROM attachment),(SELECT COUNT(*) FROM attachment_text)",
        "검색 색인 원본(메일)": "SELECT COUNT(*) FROM index_source WHERE owner_kind='mail'",
        "판단 요청(열림)": "SELECT COUNT(*) FROM decision_request WHERE status='open'",
    }
    for label, sql in queries.items():
        try:
            row = conn.execute(sql).fetchone()
            say(f"  {label}: {' / '.join(str(v) for v in row)}")
        except sqlite3.Error as exc:
            say(f"  {label}: 실패({type(exc).__name__})")


# ---------------------------------------------------------------- 3. 서버 내부 계산 시간


HEALTH_SQL = (
    "SELECT id,state,pause_reason FROM build WHERE state IN ('running','queued','paused','failed')"
    " ORDER BY CASE state WHEN 'running' THEN 0 WHEN 'paused' THEN 1 WHEN 'queued' THEN 2 ELSE 3 END,"
    "id DESC LIMIT 1"
)
CURRENT_SQL = (
    "SELECT id FROM build ORDER BY CASE state WHEN 'running' THEN 0 WHEN 'queued' THEN 1"
    " WHEN 'paused' THEN 2 WHEN 'failed' THEN 3 ELSE 4 END, id DESC LIMIT 20"
)
SOURCES_SQL = (
    "SELECT s.*, (SELECT COUNT(DISTINCT mail_id) FROM mail_copy c WHERE c.source_id=s.id) AS mail_count,"
    " (SELECT COUNT(*) FROM folder f WHERE f.source_id=s.id AND watched=1) AS folder_count"
    " FROM source s ORDER BY s.id"
)
DECISIONS_SQL = (
    "SELECT m.id, m.subject, m.sent_at, rm.reason, t.rule_id, t.reason AS triage_reason"
    " FROM decision_request_mail rm JOIN mail m ON m.id = rm.mail_id"
    " LEFT JOIN triage_result t ON t.id=(SELECT MAX(id) FROM triage_result WHERE mail_id=m.id)"
    " WHERE rm.request_id = ? AND (? IS NULL OR COALESCE(m.received_at, m.sent_at) >= ?)"
    " ORDER BY m.sent_at DESC"
)


def compute_times(conn: sqlite3.Connection, store: Any) -> None:
    say("[3] 서버 내부 계산 시간(이 PC에서 같은 함수를 직접 실행, 3회)")
    cutoff = load_cutoff(store.config)
    ids = [int(row[0]) for row in conn.execute(CURRENT_SQL)]
    say(f" 이벤트 루프에서 도는 API(이 시간 동안 서버 전체가 다른 요청을 못 받는다) · 빌드 {len(ids)}건 기준")

    say(" /api/builds/current (가져오기 화면이 실행 중 1초, 평소 5초마다)")
    parts: list[float | None] = []
    pending: list[int] = [0]

    def count() -> None:
        pending[0] = pending_pipeline_count(conn, cutoff=cutoff)

    parts.append(measure("pending_pipeline_count", count))
    parts.append(
        measure(
            f"build_status x{len(ids)}",
            lambda: [build_status(store, bid, pending_total=pending[0]) for bid in ids],
        )
    )
    parts.append(measure("stage_progress", lambda: stage_progress(conn, ids[0] if ids else None, {})))
    parts.append(measure("recent_build_errors", lambda: recent_build_errors(conn)))
    current = sum(p for p in parts if p is not None)
    say(f"  → 합계 약 {current:.0f}ms")

    say(" /api/sources (가져오기 화면: builds/current 응답이 올 때마다 함께 부른다)")
    parts = [
        measure("backlog(AI 정리 대기 수)", lambda: backlog(conn, store.config)),
        measure("출처별 메일 수", lambda: conn.execute(SOURCES_SQL).fetchall()),
        measure("office_pending", lambda: office_pending(store)),
    ]
    sources = sum(p for p in parts if p is not None)
    say(f"  → 합계 약 {sources:.0f}ms")

    say(" 기타 루프 API")
    measure("/api/health 조회", lambda: conn.execute(HEALTH_SQL).fetchall())

    def decisions() -> None:
        for request in conn.execute(
            "SELECT id FROM decision_request WHERE status='open' AND shown_at IS NOT NULL"
        ).fetchall():
            conn.execute(DECISIONS_SQL, (request[0], cutoff, cutoff)).fetchall()

    measure("/api/decisions 읽기 부분(쓰기 대기 제외)", decisions)
    loop = current + sources
    verdict = "넘음 → 요청이 쌓이기 시작한다" if loop >= 1000 else "안 넘음"
    say(f" ⇒ 가져오기 화면 1초 폴링 한 번의 루프 점유 약 {loop:.0f}ms (1000ms 기준 {verdict})")

    say(" 스레드풀에서 도는 API(그 요청만 느리다)")
    query = MailboxQuery(conn, store.config)
    measure("/api/mailbox 첫 쪽(스레드 보기)", lambda: query.page(MailboxFilter(view="thread"), None))
    measure("/api/mailbox 첫 쪽(메일 보기)", lambda: query.page(MailboxFilter(view="mail"), None))


# ---------------------------------------------------------------- 3-2. 느린 집계 쪼개 재기


def timed(name: str, action: Callable[[], object]) -> object:
    """한 번만 재고 결과 숫자(개수)도 함께 남긴다. 결과가 숫자·길이가 아니면 시간만 남긴다."""
    started = time.perf_counter()
    try:
        value = action()
    except sqlite3.Error as exc:
        say(f"  {name}: 실패({type(exc).__name__}: {str(exc)[:80]})")
        return None
    except Exception as exc:  # 다른 예외 문구는 메일 내용을 담을 수 있어 종류만 남긴다.
        say(f"  {name}: 실패({type(exc).__name__})")
        return None
    elapsed = (time.perf_counter() - started) * 1000
    shown = value if isinstance(value, int) else len(value) if isinstance(value, list | set | tuple) else None
    say(f"  {name}: {elapsed:.0f}ms" + (f" · {shown}건" if shown is not None else ""))
    return value


def breakdown(conn: sqlite3.Connection, store: Any) -> None:
    say("[3-2] 느린 집계 쪼개 재기(각 1회, 개수만 표시)")
    cutoff = load_cutoff(store.config)
    say(" pending_pipeline_count(남은 메일 수)를 조건별로")
    base = (
        " FROM mail m LEFT JOIN mail_status s ON s.mail_id=m.id"
        " WHERE (m.is_restored=0 OR s.state IN ('indexed','record_only'))"
    )

    def count(sql: str, args: tuple[Any, ...] = ()) -> int:
        return int(conn.execute(sql, args).fetchone()[0])

    timed("mail_status 뷰 전체", lambda: count("SELECT COUNT(state) FROM mail_status"))
    timed("대상 메일(조건 없이)", lambda: count("SELECT COUNT(*)" + base))
    named = {
        "정규화": normalization_pending,
        "등재 판정": triage_pending,
        "첨부 추출": extraction_pending,
        "Office 추출": waves_office_pending,
        "Markdown": rendering_pending,
        "검색 색인": indexing_pending,
        "제외 메일 Markdown 정리": rendering_cleanup,
        "제외 메일 색인 정리": indexing_cleanup,
    }
    for label, predicate in named.items():
        sql, args = predicate()
        full = "SELECT COUNT(*)" + base + f" AND ({sql})"
        timed(f"조건 {label}", partial(count, full, tuple(args)))
    scope_sql, scope_args = _scope()
    timed("전체(시작일 조건 없이)", lambda: count("SELECT COUNT(*)" + scope_sql, scope_args))
    if cutoff is not None:
        timed(
            "시작일 조건의 복원 메일 목록(eligible_since)",
            lambda: count("SELECT COUNT(*) FROM (" + eligible_since("?") + ")", (cutoff,)),
        )
    timed("전체(서버와 같음)", lambda: pending_pipeline_count(conn, cutoff=cutoff))

    say(" backlog(AI 정리 대기 수)를 단계별로")
    owners = owner_identity(conn, store.config).addresses
    timed(
        "실제 메일의 현재 등재 상태 읽기",
        lambda: [
            current_state(conn, int(r[0])) for r in conn.execute("SELECT id FROM mail WHERE is_restored=0")
        ],
    )
    timed("pending_mails(메일마다 해석 입력 재조립)", lambda: pending_mails(conn, current_state))
    timed(
        "pending_threads(스레드마다 카드 입력 재조립)",
        lambda: pending_threads(conn, current_state, owners, include_details=True),
    )
    interpreted = [
        int(r[0])
        for r in conn.execute(
            "SELECT i.mail_id FROM mail_interpretation i JOIN mail m ON m.id=i.mail_id"
            " WHERE m.is_restored=0 AND i.input_hash IS NOT NULL ORDER BY i.mail_id DESC LIMIT 100"
        )
    ]
    if not interpreted:
        say("  mail_input 한 통 평균: 표본 없음(해석한 메일 없음)")
    else:
        started = time.perf_counter()
        try:
            for mid in interpreted:
                mail_input(conn, mid, str(current_state(conn, mid)))
            each = (time.perf_counter() - started) * 1000 / len(interpreted)
            say(f"  mail_input 한 통 평균: {each:.1f}ms ({len(interpreted)}통 표본)")
        except sqlite3.Error as exc:
            say(f"  mail_input 한 통 평균: 실패({type(exc).__name__}: {str(exc)[:80]})")
        except Exception as exc:
            say(f"  mail_input 한 통 평균: 실패({type(exc).__name__})")
    threads = [int(r[0]) for r in conn.execute("SELECT id FROM thread ORDER BY id DESC LIMIT 100")]
    if not threads:
        say("  thread_input 한 스레드 평균: 표본 없음(스레드 없음)")
    else:
        started = time.perf_counter()
        try:
            for tid in threads:
                thread_input(conn, tid, current_state, owners)
            each = (time.perf_counter() - started) * 1000 / len(threads)
            say(f"  thread_input 한 스레드 평균: {each:.1f}ms ({len(threads)}개 표본)")
        except sqlite3.Error as exc:
            say(f"  thread_input 한 스레드 평균: 실패({type(exc).__name__}: {str(exc)[:80]})")
        except Exception as exc:
            say(f"  thread_input 한 스레드 평균: 실패({type(exc).__name__})")
    timed("backlog 전체(서버와 같음)", lambda: backlog(conn, store.config))


# ---------------------------------------------------------------- 4. 실제 서버 응답


def fetch(base: str, path: str, timeout: float) -> float | str:
    started = time.perf_counter()
    try:
        with urllib.request.urlopen(base + path, timeout=timeout) as response:
            response.read()
    except urllib.error.HTTPError as exc:
        return f"HTTP {exc.code}"
    except TimeoutError:
        return "시간 초과"
    except (urllib.error.URLError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        return "시간 초과" if isinstance(reason, TimeoutError) else "연결 실패"
    return (time.perf_counter() - started) * 1000


def live(port: int, watch: int) -> None:
    say(f"[4] 실제 서버 응답(127.0.0.1:{port})")
    base = f"http://127.0.0.1:{port}"
    first = fetch(base, "/api/health", 10)
    if first == "연결 실패":
        say("  서버가 꺼져 있어 건너뛴다(서버를 켜고 다시 돌리면 이 항목도 잰다)")
        return
    if isinstance(first, str):
        say(f"  /api/health 첫 요청: {first} (10초 안에 답하지 않으면 이미 막힌 상태)")
    for path in ("/api/health", "/api/builds/current", "/api/sources", LOOP_PROBE):
        values: list[float] = []
        failures: Counter[str] = Counter()
        for _ in range(5):
            result = fetch(base, path, 30)
            if isinstance(result, str):
                failures[result] += 1
            else:
                values.append(result)
        failed = f" · 실패 {dict(failures)}" if failures else ""
        say(f"  {path} 5회: {ms(values)}{failed}")
    if watch <= 0:
        return
    say(f" 루프 응답성 관찰 {watch}초: {LOOP_PROBE}를 0.25초마다 부른다(DB를 읽지 않는 요청)")
    say("  이 동안 평소처럼 화면을 쓰면(메일함·질문·가져오기 탭) 멈춤이 기록된다.")
    values = []
    stalls: list[str] = []
    failures = Counter()
    deadline = time.monotonic() + watch
    while time.monotonic() < deadline:
        started = time.monotonic()
        stamp = datetime.now().strftime("%H:%M:%S")
        result = fetch(base, LOOP_PROBE, 30)
        if isinstance(result, str):
            failures[result] += 1
            stalls.append(f"{stamp} {result}")
        else:
            values.append(result)
            if result >= STALL_MS:
                stalls.append(f"{stamp} {result / 1000:.1f}초")
        time.sleep(max(0.0, 0.25 - (time.monotonic() - started)))
    say(f"  요청 {len(values) + sum(failures.values())}회: {ms(values)}")
    say(f"  {STALL_MS}ms 넘은 멈춤 {len(stalls)}회" + (f" · 실패 {dict(failures)}" if failures else ""))
    for line in stalls[:15]:
        say(f"    {line}")
    if len(stalls) > 15:
        say(f"    … 외 {len(stalls) - 15}회")


# ---------------------------------------------------------------- 5. 로그 요약


def read_json_lines(paths: list[Path]) -> list[dict[str, Any]]:
    items = []
    for path in paths:
        with path.open(encoding="utf-8", errors="replace") as handle:
            for line in handle:
                try:
                    value = json.loads(line)
                except ValueError:
                    continue
                if isinstance(value, dict):
                    items.append(value)
    return items


def logs(data_dir: Path) -> None:
    say("[5] 로그 요약")
    folder = data_dir / "logs"
    server = sorted(folder.glob("server.log*"))
    if not server:
        say("  server.log 없음")
        return
    records = read_json_lines(server)
    times = sorted(str(r["time"]) for r in records if "time" in r)
    if times:
        say(f"  server.log {len(server)}개 · {len(records)}줄 · {times[0][:16]} ~ {times[-1][:16]}")

    slow: defaultdict[str, list[float]] = defaultdict(list)
    last: defaultdict[str, list[str]] = defaultdict(list)
    levels: Counter[str] = Counter()
    for record in records:
        event = str(record.get("event", ""))
        if event == "slow_request":
            key = f"{record.get('method', '')} {record.get('route', '')}"
            slow[key].append(float(record.get("seconds", 0)) * 1000)
            last[key].append(str(record.get("time", ""))[:19])
        if record.get("level") in {"WARNING", "ERROR", "CRITICAL"} and event not in {
            "slow_request",
            "slow_write",
            "write_wait",
        }:
            levels[f"{record.get('level')} {event}"] += 1
        if event in RARE:
            last["@" + event].append(str(record.get("time", ""))[:19])

    say(" 느린 요청(slow_request, 1초 넘음) · SSE(/events)는 원래 오래 열려 있어 따로 센다")
    regular = {k: v for k, v in slow.items() if not k.endswith("/events")}
    for key, values in sorted(regular.items(), key=lambda kv: -len(kv[1]))[:15]:
        say(f"  {len(values)}회 {key}: {ms(values)} · 최근 {', '.join(sorted(last[key])[-3:])}")
    streams = sum(len(v) for k, v in slow.items() if k.endswith("/events"))
    say(f"  (SSE 연결 {streams}회는 제외)" if streams else "  (SSE 기록 없음)")
    if not regular:
        say("  느린 일반 요청 기록 없음")

    held: defaultdict[str, list[float]] = defaultdict(list)
    waits: defaultdict[str, list[float]] = defaultdict(list)
    timeouts: Counter[str] = Counter()
    for record in records:
        event = str(record.get("event", ""))
        if event == "slow_write":
            held[str(record.get("category", ""))].append(float(record.get("seconds", 0)) * 1000)
        elif event == "write_wait":
            key = str(record.get("category", ""))
            waits[key].append(float(record.get("waited_seconds", 0)) * 1000)
            if record.get("detail") == "timeout":
                timeouts[key] += 1
    say(" 적재가 쓰기를 2초 넘게 잡은 트랜잭션(slow_write, 작업 종류별)")
    for key, values in sorted(held.items(), key=lambda kv: -max(kv[1]))[:12]:
        say(f"  {len(values)}회 {key}: {ms(values)}")
    if not held:
        say("  기록 없음(이 판 이후 기록됨)")
    say(" 요청 쪽 쓰기가 차례를 1초 넘게 기다림(write_wait, 호출 위치별 · 5초 초과는 오류)")
    for key, values in sorted(waits.items(), key=lambda kv: -len(kv[1]))[:12]:
        say(f"  {len(values)}회 {key}: {ms(values)} · 시간 초과 {timeouts[key]}회")
    if not waits:
        say("  기록 없음(이 판 이후 기록됨)")

    say(" 주요 사건(건수 · 최근 시각 5개)")
    for event in sorted(RARE):
        stamps = sorted(last["@" + event])
        if stamps:
            say(f"  {event} {len(stamps)}회 · {', '.join(stamps[-5:])}")
    say(" 경고·오류 이벤트 상위(slow_request·slow_write·write_wait 제외)")
    for key, value in levels.most_common(12):
        say(f"  {value}회 {key}")

    model = folder / "model.log"
    if model.exists():
        ops: defaultdict[str, list[float]] = defaultdict(list)
        for record in read_json_lines([model]):
            if record.get("event") == "model_operation" and "seconds" in record:
                ops[str(record.get("category", ""))].append(float(record["seconds"]) * 1000)
        say(" 모델 프로세스 연산(model.log, 최대 2초 넘은 종류만)")
        shown = False
        for category, values in sorted(ops.items(), key=lambda kv: -max(kv[1])):
            if max(values) >= 2000:
                say(f"  {category} {len(values)}회: {ms(values)}")
                shown = True
        if not shown:
            say("  2초 넘은 모델 연산 없음")


# ---------------------------------------------------------------- 실행


def main() -> None:
    defaults = Settings.from_env()
    parser = argparse.ArgumentParser(description="웹 화면 지연·먹통 진단(읽기 전용)")
    parser.add_argument("--data-dir", type=Path, default=defaults.data_dir)
    parser.add_argument("--config-dir", type=Path, default=defaults.config_dir)
    parser.add_argument("--port", type=int, default=defaults.port)
    parser.add_argument("--watch", type=int, default=30, help="서버 응답 멈춤을 지켜볼 초(0이면 안 본다)")
    parser.add_argument("--no-http", action="store_true", help="서버에 요청을 보내지 않는다")
    parser.add_argument("--out", type=Path, help="결과 파일(기본: 데이터 폴더의 logs)")
    args = parser.parse_args()

    data_dir: Path = args.data_dir
    db = data_dir / DB_FILE
    if not db.exists():
        sys.exit(f"{db}가 없습니다. --data-dir로 데이터 폴더를 지정하세요.")
    say(f"웹 지연·먹통 진단 · {datetime.now():%Y-%m-%d %H:%M:%S}")
    say()
    environment(data_dir)
    say()
    conn = connect(db, readonly=True)
    try:
        rows = conn.execute("SELECT namespace,version FROM schema_migration")
        applied = {(str(r[0]), int(r[1])) for r in rows}
        missing = {(m.namespace, m.version) for m in MIGRATIONS} - applied
        if missing:
            say(f"[주의] DB가 이 코드보다 이전 판이다(적용 안 된 마이그레이션 {len(missing)}개).")
            say("       이 코드로 서버를 한 번 켠 뒤 다시 돌리면 아래 [3]의 실패 항목도 잰다.")
            say()
        store = SimpleNamespace(writer=conn, config=config_store(args.config_dir), data_dir=data_dir)
        table_sizes(conn)
        say()
        compute_times(conn, store)
        say()
        breakdown(conn, store)
    finally:
        conn.close()
    say()
    if args.no_http:
        say("[4] 실제 서버 응답: --no-http로 건너뜀")
    else:
        live(args.port, args.watch)
    say()
    logs(data_dir)

    out: Path = args.out or data_dir / "logs" / f"diag_web_hang_{datetime.now():%Y%m%d_%H%M%S}.txt"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(LINES) + "\n", encoding="utf-8")
    print(f"\n결과 저장: {out}")


if __name__ == "__main__":
    main()
