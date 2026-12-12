# ruff: noqa: S310, S607, S608 - 진단 도구: 로컬 서버 GET·nvidia-smi·서버와 같은 고정 SQL
"""웹 화면 지연·먹통 진단(읽기 전용). 서버를 켠 채로 돌려도 된다.

DB는 읽기 전용(mode=ro)으로만 열고 마이그레이션·쓰기를 하지 않는다. 서버에는 부작용 없는 GET만 보낸다
(메일함·검색처럼 적재를 자동 일시중지시키는 요청과 쓰기를 하는 판단함 요청은 보내지 않는다).
--scenario만 화면과 똑같이 판단함 열기(대기 중 판단 요청을 보이게 표시하는 쓰기)·질문 탭·설정 탭 읽기·메일함
요청(--browse 동안, 가져오기가 10분 쉼)을 보낸다. --ask를 함께 주면 실제 질문 하나를 보내고(LLM 호출)
끝나면 그 대화를 지운다. 판단 응답·다시 시도·취소·설정 저장은 어느 경우에도 보내지 않는다.
출력에는 숫자·시각·API 경로·이벤트 이름만 담고 메일 제목·본문·주소·이름·예외 문구는 담지 않는다.

  uv run python scripts/diag_web_hang.py
  uv run python scripts/diag_web_hang.py --watch 300      (5분 동안 서버 응답 멈춤을 지켜본다)
  uv run python scripts/diag_web_hang.py --data-dir D:\\MailData --no-http
  uv run python scripts/diag_web_hang.py --scenario --watch 300 --wait-build
      (가져오기가 시작되기를 기다렸다가 5분 동안 화면 요청을 흉내 내며 멈춤과 그때 겹친 요청을 기록한다.
       마지막 60초는 메일함도 흉내 내므로 가져오기가 10분 쉰다. --browse 0이면 메일함은 뺀다)
  uv run python scripts/diag_web_hang.py --scenario --watch 300 --wait-build --ask
      (위와 같고, 처음에 실제 질문 하나를 보내 답이 도는 동안의 멈춤도 잰다)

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
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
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
RECOUNT_SECONDS = 5  # 대기 수가 직전 값일 때 화면이 다시 읽는 간격(web/src/build.tsx RECOUNT_MS)
# 설정 화면이 탭을 열 때 함께 보내는 읽기(web/src/build.tsx SettingsView와 그 안의 카드). 접힌 "고급" 안도
# 탭을 열 때 읽는다. 경로가 없어지면 tests/test_diag_web_hang.py가 실패한다.
SETTINGS_TABS = {
    "일반": (
        "/api/settings/config",
        "/api/settings/profile",
        "/api/settings/start-date",
        "/api/sources/scan",
        "/api/settings/interpretation-schedule",
        "/api/sources",
        "/api/schedule",
        "/api/settings/mailbox",
        "/api/settings/viewer",
        "/api/settings/office",
        "/api/settings/interpretation-parallel",
        "/api/settings/gpu",
        "/api/search/evaluation/recent",
        "/api/search/evaluation/questions",
        "/api/search/settings",
        "/api/reset",
        "/api/embedding/candidates",
        "/api/embedding/download",
    ),
    "LLM 단계": ("/api/llm/models", "/api/llm/endpoints", "/api/llm/stages"),
    "에이전트": ("/api/qa/settings", "/api/qa/eval", "/api/llm/endpoints"),
    "도구": ("/api/qa/tools",),
}
BROWSER_CONNECTIONS = 6  # 브라우저가 한 서버에 동시에 여는 연결 수
LOOP_PROBE = "/api/ping"  # 파일·DB·요청 스레드를 쓰지 않는 라우트: 이벤트 루프 응답성만 본다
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
    say(
        f"  mailmgr {__version__} · Python {platform.python_version()}"
        f" · SQLite {sqlite3.sqlite_version} · {platform.platform(terse=True)}"
    )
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
    say(f" 요청 스레드에서 도는 API(읽기 연결을 따로 열어 그 요청만 느리다) · 빌드 {len(ids)}건 기준")

    say(" /api/builds/current (가져오기 화면이 실행 중 1초, 평소 5초마다)")
    parts: list[float | None] = []
    pending: list[int] = [0]

    def count() -> None:
        pending[0] = pending_pipeline_count(conn, cutoff=cutoff)

    pending_ms = measure("pending_pipeline_count(30초 캐시가 없을 때)", count)
    parts.append(
        measure(
            f"build_status x{len(ids)}",
            lambda: [build_status(store, bid, pending_total=pending[0]) for bid in ids],
        )
    )
    parts.append(measure("stage_progress", lambda: stage_progress(conn, ids[0] if ids else None, {})))
    parts.append(measure("recent_build_errors", lambda: recent_build_errors(conn)))
    current = sum(p for p in parts if p is not None)
    say(f"  → 응답 시간 약 {current:.0f}ms · 캐시가 없으면 약 {current + (pending_ms or 0):.0f}ms")

    say(" /api/sources (가져오기 화면: 처음·빌드 상태가 바뀔 때·30초마다)")
    backlog_ms = measure(
        "backlog(AI 정리 대기 수, 뒤에서 다시 세는 시간)", lambda: backlog(conn, store.config)
    )
    parts = [
        measure("출처별 메일 수", lambda: conn.execute(SOURCES_SQL).fetchall()),
        measure("office_pending", lambda: office_pending(store)),
    ]
    sources = sum(p for p in parts if p is not None)
    say(f"  → 응답 시간 약 {sources:.0f}ms · 직전 값이 없으면 약 {sources + (backlog_ms or 0):.0f}ms")
    say("  직전 값이 없는 때는 서버를 막 켰거나 시작일·AI 정리 시간대·프로필 주소를 바꾼 직후뿐이다")
    say("  DB에 커밋이 있으면 직전 값을 먼저 답하고 뒤 스레드에서 다시 센다")
    # 화면은 앞 응답을 받은 뒤 다음 요청을 보내고 같은 집계는 한 번만 계산하므로 느려도 요청이 쌓이지 않는다.
    verdict = "예" if current >= 1000 else "아니오"
    say(f" ⇒ 가져오기 화면 1초 갱신의 응답이 1초를 넘는가: {verdict} (캐시가 있을 때 {current:.0f}ms)")

    say(" 판단함·메일함")

    def decisions() -> None:
        for request in conn.execute(
            "SELECT id FROM decision_request WHERE status='open' AND shown_at IS NOT NULL"
        ).fetchall():
            conn.execute(DECISIONS_SQL, (request[0], cutoff, cutoff)).fetchall()

    measure("/api/decisions 읽기 부분(쓰기 대기 제외)", decisions)
    query = MailboxQuery(conn, store.config)
    measure("/api/mailbox 첫 쪽(스레드 보기)", lambda: query.page(MailboxFilter(view="thread"), None))
    measure("/api/mailbox 첫 쪽(메일 보기)", lambda: query.page(MailboxFilter(view="mail"), None))

    say(" 이벤트 루프에서 도는 API(이 시간 동안 서버 전체가 다른 요청을 못 받는다)")
    health = measure("/api/health 조회", lambda: conn.execute(HEALTH_SQL).fetchall())
    if health is not None:
        verdict = "예" if health >= STALL_MS else "아니오"
        say(f" ⇒ 상태 확인 한 번이 루프를 {STALL_MS}ms 넘게 잡는가: {verdict}")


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
    plan_scope, plan_args = _scope(cutoff=cutoff)
    plan_sql = ("SELECT COUNT(*)" if cutoff is None else "SELECT m.id,m.is_restored") + plan_scope
    say("  전체 조회 EXPLAIN QUERY PLAN(계획 글만)")
    try:
        for row in conn.execute("EXPLAIN QUERY PLAN " + plan_sql, plan_args):
            say(f"    [{row['id']}/{row['parent']}] {row['detail']}")
    except sqlite3.Error as exc:
        say(f"    실패({type(exc).__name__}: {str(exc)[:80]})")
    if cutoff is not None:
        say("  eligible_since 단독 EXPLAIN QUERY PLAN(계획 글만)")
        try:
            for row in conn.execute("EXPLAIN QUERY PLAN " + eligible_since("?"), (cutoff,)):
                say(f"    [{row['id']}/{row['parent']}] {row['detail']}")
        except sqlite3.Error as exc:
            say(f"    실패({type(exc).__name__}: {str(exc)[:80]})")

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


def live(port: int, watch: int, scenario: ScenarioOptions | None = None) -> None:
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
    if scenario is not None:
        run_scenario(base, watch, scenario)
        return
    say(f" 루프 응답성 관찰 {watch}초: {LOOP_PROBE}를 0.25초마다 부른다(파일·DB를 읽지 않는 요청)")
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


# ---------------------------------------------------------------- 4-2. 화면 흉내 시나리오


@dataclass(frozen=True)
class ScenarioOptions:
    browse: int  # 마지막 몇 초 동안 메일함도 흉내 낼지(0이면 안 함)
    wait_build: int  # 가져오기가 시작될 때까지 기다릴 최대 초(0이면 바로 시작)
    question: str | None = None  # 시나리오 시작 때 실제로 보낼 질문(None이면 보내지 않음)


DEFAULT_QUESTION = "지난달에 받은 메일 중 내가 회신해야 하는 것은?"


def send_json(base: str, method: str, path: str, payload: Any, timeout: float) -> tuple[float | str, Any]:
    """POST·DELETE 한 번. 질문 보내기(--ask)와 그 대화 지우기에만 쓴다."""
    data = None if payload is None else json.dumps(payload).encode()
    request = urllib.request.Request(base + path, data=data, method=method)
    if data is not None:
        request.add_header("Content-Type", "application/json")
    started = time.perf_counter()
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read()
    except urllib.error.HTTPError as exc:
        return f"HTTP {exc.code}", None
    except (urllib.error.URLError, OSError):
        return "연결 실패", None
    elapsed = (time.perf_counter() - started) * 1000
    try:
        return elapsed, json.loads(body)
    except ValueError:
        return elapsed, None


def follow_events(base: str, path: str, until: float, on_event: Callable[[], None]) -> str:
    """SSE를 끝(서버가 닫음)이나 until까지 읽는다. 사건 내용은 버리고 개수만 on_event로 알린다."""
    try:
        with urllib.request.urlopen(base + path, timeout=30) as response:
            for raw in response:
                if raw.startswith(b"data:"):
                    on_event()
                if time.monotonic() >= until:
                    return "시나리오 끝"
    except urllib.error.HTTPError as exc:
        return f"HTTP {exc.code}"
    except TimeoutError:
        return "30초 동안 아무것도 오지 않음"
    except (urllib.error.URLError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        return "30초 동안 아무것도 오지 않음" if isinstance(reason, TimeoutError) else "연결 끊김"
    return "서버가 닫음"


def fetch_json(base: str, path: str, timeout: float) -> tuple[float | str, Any]:
    """시간(ms) 또는 실패 문구와 JSON 본문. 본문은 다음 요청을 고르는 데만 쓰고 출력하지 않는다."""
    started = time.perf_counter()
    try:
        with urllib.request.urlopen(base + path, timeout=timeout) as response:
            body = response.read()
    except urllib.error.HTTPError as exc:
        return f"HTTP {exc.code}", None
    except TimeoutError:
        return "시간 초과", None
    except (urllib.error.URLError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        return ("시간 초과" if isinstance(reason, TimeoutError) else "연결 실패"), None
    elapsed = (time.perf_counter() - started) * 1000
    try:
        return elapsed, json.loads(body)
    except ValueError:
        return elapsed, None


def route_of(path: str) -> str:
    """기록용 경로 틀: 숫자·질의 문자열을 지운다(메일·스레드 번호도 남기지 않는다)."""
    route = path.split("?", 1)[0]
    return "/".join("{n}" if part.isdigit() else part for part in route.split("/"))


class Scenario:
    """화면이 보내는 요청을 같은 주기로 흉내 내며, 요청별 시간과 그때 진행 중이던 요청을 기록한다."""

    def __init__(self, base: str, until: float, browse_from: float | None) -> None:
        self.base, self.until, self.browse_from = base, until, browse_from
        self.lock = threading.Lock()
        self.inflight: dict[int, tuple[str, float]] = {}
        self.times: defaultdict[str, list[float]] = defaultdict(list)
        self.errors: defaultdict[str, Counter[str]] = defaultdict(Counter)
        self.done: list[tuple[str, float, float]] = []  # (경로 틀, 시작, 끝) — 멈춤과 겹친 요청을 찾는다
        self.next_id = 0
        self.asking = False  # --ask 질문이 도는 중(멈춤 줄에 표시)
        self.ask_report: list[str] = []
        self.watched_turns: set[int] = set()

    def get(self, path: str, timeout: float = 60) -> Any:
        route = route_of(path)
        with self.lock:
            self.next_id += 1
            key = self.next_id
            self.inflight[key] = (route, time.monotonic())
        try:
            result, body = fetch_json(self.base, path, timeout)
        finally:
            with self.lock:
                route, started = self.inflight.pop(key)
                self.done.append((route, started, time.monotonic()))
        with self.lock:
            if isinstance(result, str):
                self.errors[route][result] += 1
            else:
                self.times[route].append(result)
        return body

    def overlapping(self, start: float, end: float) -> list[str]:
        """[start, end]와 겹친 시나리오 요청(진행 중 포함). 오래 걸린 순, 경로마다 한 번."""
        now = time.monotonic()
        with self.lock:
            spans = [*self.done, *((route, began, now) for route, began in self.inflight.values())]
        longest: dict[str, float] = {}
        for route, began, finished in spans:
            if began < end and finished > start:
                longest[route] = max(longest.get(route, 0.0), finished - began)
        ranked = sorted(longest.items(), key=lambda kv: -kv[1])
        return [f"{route}({seconds:.1f}초)" for route, seconds in ranked]

    def alive(self) -> bool:
        return time.monotonic() < self.until

    def pause(self, seconds: float) -> None:
        time.sleep(max(0.0, min(seconds, self.until - time.monotonic())))

    def health(self) -> None:
        # 상단 상태 표시: 5초마다.
        while self.alive():
            self.get("/api/health", 10)
            self.pause(5)

    def build_tab(self) -> None:
        # 가져오기 탭(web/src/build.tsx): 앞 응답이 끝난 뒤 실행 중 1초·평소 5초. /sources는 처음·빌드
        # 상태 묶음이 바뀔 때·30초마다(쉬는 동안 대기 수가 직전 값이면 5초 뒤). 실패가 있는 빌드는
        # 카드가 뜰 때와 실패 수가 바뀔 때 실패 목록을 읽는다.
        stale = self.recounting(self.get("/api/sources"))
        states, sources_at = None, time.monotonic()
        failures_seen: dict[int, int] = {}
        while self.alive():
            body = self.get("/api/builds/current")
            items = body.get("items", []) if isinstance(body, dict) else []
            running = any(item.get("state") in {"queued", "running"} for item in items)
            key = ",".join(f"{item.get('id')}:{item.get('state')}" for item in items)
            wait = RECOUNT_SECONDS if stale and not running else 30
            if states is not None and (key != states or time.monotonic() - sources_at >= wait):
                stale = self.recounting(self.get("/api/sources"))
                sources_at = time.monotonic()
            states = key
            for item in items:
                count = sum(int(step.get("failures") or 0) for step in item.get("steps", []))
                bid = int(item.get("id", 0))
                if count > 0 and failures_seen.get(bid) != count:
                    failures_seen[bid] = count
                    self.get(f"/api/builds/{bid}/failures")
            self.pause(1 if running else 5)

    @staticmethod
    def recounting(sources: Any) -> bool:
        return bool(sources.get("interpretation_stale")) if isinstance(sources, dict) else False

    def settings_tab(self) -> None:
        # 설정 탭: 하위 탭을 차례로 연다. 한 탭의 읽기는 브라우저처럼 한꺼번에 보낸다(읽기만).
        # 화면이 받아 두고 다시 쓰는 설정 읽기도 매번 보내 탭을 처음 연 때를 잰다.
        self.pause(10)  # 가져오기·질문 탭의 첫 읽기와 떼어 겹친 요청을 구별하기 쉽게 한다
        while self.alive():
            for paths in SETTINGS_TABS.values():
                with ThreadPoolExecutor(max_workers=BROWSER_CONNECTIONS) as pool:
                    list(pool.map(self.get, paths))
                if not self.alive():
                    return
                self.pause(3)
            self.pause(30)

    def decisions(self) -> None:
        # 판단함 열기(목록만, 응답 버튼은 누르지 않는다): 30초마다.
        while self.alive():
            self.get("/api/decisions")
            self.pause(30)

    def ask_tab(self) -> None:
        # 질문 탭 열기(읽기만, web/src/ask.tsx): 도구 목록(한 번)·설정·대화 목록·최근 대화와 문맥. 30초마다
        # 다시 연다. 다른 질문이 실행 중이면 화면처럼 그 진행 스트림에 붙는다(내용은 읽고 버린다).
        self.get("/api/qa/tools")
        while self.alive():
            settings = self.get("/api/qa/settings")
            listed = self.get("/api/qa/conversations")
            items = listed.get("items", []) if isinstance(listed, dict) else []
            if items and self.alive():
                cid = int(items[0].get("id", 0))
                self.get(f"/api/qa/conversations/{cid}")
                self.get(f"/api/qa/conversations/{cid}/context")
            running = settings.get("running_turn_id") if isinstance(settings, dict) else None
            if running and int(running) not in self.watched_turns and not self.asking:
                self.watched_turns.add(int(running))
                follow_events(
                    self.base, f"/api/qa/turns/{int(running)}/events?after=0", self.until, lambda: None
                )
            self.pause(30)

    def ask(self, question: str) -> None:
        # 실제 질문 하나(--ask): 보내고 끝날 때까지 진행 스트림을 받은 뒤 만든 대화를 지운다.
        # 질문·답변 글은 남기지 않고 시간·사건 수·상태만 적는다.
        report = self.ask_report
        posted, body = send_json(self.base, "POST", "/api/qa/ask", {"question": question}, 60)
        if isinstance(posted, str) or not isinstance(body, dict):
            report.append(
                f"질문 보내기 실패: {posted}" + (" (다른 질문이 실행 중)" if posted == "HTTP 409" else "")
            )
            return
        cid, tid = int(body["conversation_id"]), int(body["turn_id"])
        self.watched_turns.add(tid)
        report.append(f"질문 접수 {posted:.0f}ms")
        started = time.monotonic()
        first: list[float] = []
        count = [0]

        def on_event() -> None:
            count[0] += 1
            if not first:
                first.append(time.monotonic() - started)

        self.asking = True
        try:
            ended = follow_events(self.base, f"/api/qa/turns/{tid}/events?after=0", self.until, on_event)
        finally:
            self.asking = False
        elapsed = time.monotonic() - started
        first_text = f"{first[0]:.1f}초" if first else "없음"
        report.append(
            f"진행 사건 {count[0]}개 · 첫 사건까지 {first_text} · 스트림 {elapsed:.1f}초 뒤 {ended}"
        )
        _, turn = fetch_json(self.base, f"/api/qa/turns/{tid}", 30)
        status = turn.get("status") if isinstance(turn, dict) else None
        if status == "running":
            send_json(self.base, "POST", f"/api/qa/turns/{tid}/stop", None, 30)
            report.append("시나리오가 끝날 때까지 답이 끝나지 않아 중지했다")
        else:
            report.append(f"질문 상태: {status}")
        removed, _ = send_json(self.base, "DELETE", f"/api/qa/conversations/{cid}", None, 60)
        report.append(
            "만든 대화 지움" if not isinstance(removed, str) else f"만든 대화 지우기 실패: {removed}"
        )

    def browse(self) -> None:
        # 메일함: 스레드 보기 첫 쪽·다음 쪽, 스레드 펼치기, 메일 하나 열기, 메일 보기 첫 쪽. 5초 간격.
        if self.browse_from is None:
            return
        self.pause(self.browse_from - time.monotonic())
        while self.alive():
            page = self.get("/api/mailbox?view=thread")
            items = page.get("items", []) if isinstance(page, dict) else []
            cursor = page.get("next_cursor") if isinstance(page, dict) else None
            if cursor:
                self.get("/api/mailbox?view=thread&cursor=" + urllib.parse.quote(str(cursor)))
            thread = next((i.get("thread_id") for i in items if i.get("thread_id")), None)
            if thread is not None and self.alive():
                self.get(f"/api/mailbox/threads/{int(thread)}")
            mail = next((i.get("mail_id") for i in items if i.get("mail_id")), None)
            if mail is not None and self.alive():
                self.get(f"/api/mails/{int(mail)}")
            if self.alive():
                self.get("/api/mailbox?view=mail")
            self.pause(5)


def wait_for_build(base: str, limit: int) -> bool:
    shown = f"{limit // 60}분" if limit >= 120 else f"{limit}초"
    say(f" 가져오기가 시작되기를 최대 {shown} 기다린다(10초마다 /api/health 확인)")
    deadline = time.monotonic() + limit
    while time.monotonic() < deadline:
        _, body = fetch_json(base, "/api/health", 30)
        build = body.get("build") if isinstance(body, dict) else None
        if isinstance(build, dict) and build.get("state") == "running":
            say(f"  {datetime.now():%H:%M:%S} 가져오기 실행 중 확인 → 시나리오 시작")
            return True
        time.sleep(10)
    say("  기다리는 동안 가져오기가 시작되지 않아 그대로 시작한다(쓰기 잠금 겹침은 재지 못할 수 있다)")
    return False


def run_scenario(base: str, watch: int, options: ScenarioOptions) -> None:
    if options.wait_build > 0:
        wait_for_build(base, options.wait_build)
    start = time.monotonic()
    until = start + watch
    browse = min(options.browse, watch)
    browse_from = until - browse if browse > 0 else None
    say(f" 화면 흉내 시나리오 {watch}초 · {datetime.now():%H:%M:%S} 시작")
    say("  상단 상태 5초 · 가져오기 탭(실행 중 1초/평소 5초, 가져올 곳·실패 목록) · 판단함 30초")
    if browse_from is not None:
        say(f"  마지막 {browse}초는 메일함도 흉내 낸다(가져오기가 사용 중 자동 멈춤으로 10분 쉰다)")
    say("  질문 탭은 30초마다 열어 대화 목록·최근 대화·문맥을 읽는다")
    say("  설정 탭은 하위 탭 4개를 차례로 열고 30초 쉰다(읽기만)")
    if options.question is not None:
        say("  처음에 실제 질문 하나를 보내고 끝까지 진행을 받은 뒤 만든 대화를 지운다(--ask)")
    say("  판단 응답·다시 시도·취소·설정 저장은 보내지 않는다")
    scenario = Scenario(base, until, browse_from)
    targets: list[Callable[[], None]] = [
        scenario.health,
        scenario.build_tab,
        scenario.decisions,
        scenario.ask_tab,
        scenario.settings_tab,
        scenario.browse,
    ]
    if options.question is not None:
        targets.append(partial(scenario.ask, options.question))
    workers = [threading.Thread(target=target, daemon=True) for target in targets]
    for worker in workers:
        worker.start()
    values: list[float] = []
    stalls: list[str] = []
    failures: Counter[str] = Counter()
    browse_noted = False
    while time.monotonic() < until:
        started = time.monotonic()
        stamp = datetime.now().strftime("%H:%M:%S")
        if browse_from is not None and not browse_noted and started >= browse_from:
            browse_noted = True
            stalls.append(f"{stamp} ── 여기부터 메일함 흉내 ──")
        result = fetch(base, LOOP_PROBE, 30)
        if isinstance(result, str) or result >= STALL_MS:
            shown = result if isinstance(result, str) else f"{result / 1000:.1f}초"
            if isinstance(result, str):
                failures[result] += 1
            busy = scenario.overlapping(started, time.monotonic())
            note = " · 질문 실행 중" if scenario.asking else ""
            stalls.append(f"{stamp} {shown}{note} · 겹친 화면 요청: {', '.join(busy) or '없음'}")
        if not isinstance(result, str):
            values.append(result)
        time.sleep(max(0.0, 0.25 - (time.monotonic() - started)))
    for worker in workers:
        worker.join(timeout=120)
    say(f"  루프 관찰 {len(values) + sum(failures.values())}회: {ms(values)}")
    count = sum(1 for line in stalls if "──" not in line)
    say(f"  {STALL_MS}ms 넘은 멈춤 {count}회" + (f" · 실패 {dict(failures)}" if failures else ""))
    for line in stalls[:25]:
        say(f"    {line}")
    if len(stalls) > 25:
        say(f"    … 외 {len(stalls) - 25}줄")
    if scenario.ask_report:
        say("  질문 보내기(--ask)")
        for line in scenario.ask_report:
            say(f"   {line}")
    say("  시나리오 요청별 응답 시간")
    for route in sorted(set(scenario.times) | set(scenario.errors)):
        errors = scenario.errors.get(route)
        failed = f" · 실패 {dict(errors)}" if errors else ""
        total = len(scenario.times.get(route, [])) + (sum(errors.values()) if errors else 0)
        say(f"   {total}회 {route}: {ms(scenario.times.get(route, []))}{failed}")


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


STALL_KIND = {"frozen": "프로세스 전체가 멈춤", "ongoing": "끝나기 전 기록"}


def loop_stalls(records: list[dict[str, Any]]) -> None:
    """서버가 스스로 남긴 멈춤(loop_stall). 코드 위치(모듈:함수:줄)만 있고 값은 없다."""
    say(" 서버 전체가 0.5초 넘게 멈춘 순간(loop_stall, 루프가 있던 코드 위치별)")
    if not records:
        say("  기록 없음")
        return
    groups: defaultdict[str, list[dict[str, Any]]] = defaultdict(list)
    for record in records:
        kind = STALL_KIND.get(str(record.get("detail", "")))
        place = str(record.get("category", "")) or "위치 모름"
        groups[f"{place} ({kind})" if kind else place].append(record)
    for key, items in sorted(groups.items(), key=lambda kv: -len(kv[1]))[:12]:
        values = [float(item.get("seconds", 0)) * 1000 for item in items]
        stamps = ", ".join(str(item.get("time", ""))[:19] for item in items[-3:])
        say(f"  {len(items)}회 {key}: {ms(values)} · 최근 {stamps}")
        # 루프가 쉬는 자리에서 늦었다면 함께 일하던 스레드가 원인 후보다.
        busy = Counter(str(place) for item in items for place in item.get("threads") or [])
        for place, count in busy.most_common(4):
            say(f"     함께 일하던 스레드 {count}회: {place}")


def timings(records: list[dict[str, Any]]) -> None:
    """느린 요청(slow_request)·루프 멈춤(loop_stall)·긴 쓰기(slow_write)·쓰기 대기(write_wait) 집계."""
    slow: defaultdict[str, list[float]] = defaultdict(list)
    recent: defaultdict[str, list[str]] = defaultdict(list)
    held: defaultdict[str, list[float]] = defaultdict(list)
    waits: defaultdict[str, list[float]] = defaultdict(list)
    timeouts: Counter[str] = Counter()
    stalls: list[dict[str, Any]] = []
    for record in records:
        event = str(record.get("event", ""))
        if event == "slow_request":
            key = f"{record.get('method', '')} {record.get('route', '')}"
            slow[key].append(float(record.get("seconds", 0)) * 1000)
            recent[key].append(str(record.get("time", ""))[:19])
        elif event == "loop_stall":
            stalls.append(record)
        elif event == "slow_write":
            held[str(record.get("category", ""))].append(float(record.get("seconds", 0)) * 1000)
        elif event == "write_wait":
            key = str(record.get("category", ""))
            waits[key].append(float(record.get("waited_seconds", 0)) * 1000)
            if record.get("detail") == "timeout":
                timeouts[key] += 1

    say(" 느린 요청(slow_request, 1초 넘음) · SSE(/events)는 원래 오래 열려 있어 따로 센다")
    regular = {k: v for k, v in slow.items() if not k.endswith("/events")}
    for key, values in sorted(regular.items(), key=lambda kv: -len(kv[1]))[:15]:
        say(f"  {len(values)}회 {key}: {ms(values)} · 최근 {', '.join(sorted(recent[key])[-3:])}")
    streams = sum(len(v) for k, v in slow.items() if k.endswith("/events"))
    say(f"  (SSE 연결 {streams}회는 제외)" if streams else "  (SSE 기록 없음)")
    if not regular:
        say("  느린 일반 요청 기록 없음")
    loop_stalls(stalls)
    say(" 적재가 쓰기를 2초 넘게 잡은 트랜잭션(slow_write, 작업 종류별)")
    for key, values in sorted(held.items(), key=lambda kv: -max(kv[1]))[:12]:
        say(f"  {len(values)}회 {key}: {ms(values)}")
    if not held:
        say("  기록 없음")
    say(" 요청 쪽 쓰기가 차례를 1초 넘게 기다림(write_wait, 호출 위치별 · 5초 초과는 오류)")
    for key, values in sorted(waits.items(), key=lambda kv: -len(kv[1]))[:12]:
        say(f"  {len(values)}회 {key}: {ms(values)} · 시간 초과 {timeouts[key]}회")
    if not waits:
        say("  기록 없음")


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

    last: defaultdict[str, list[str]] = defaultdict(list)
    levels: Counter[str] = Counter()
    for record in records:
        event = str(record.get("event", ""))
        if record.get("level") in {"WARNING", "ERROR", "CRITICAL"} and event not in {
            "slow_request",
            "loop_stall",
            "slow_write",
            "write_wait",
        }:
            levels[f"{record.get('level')} {event}"] += 1
        if event in RARE:
            last["@" + event].append(str(record.get("time", ""))[:19])

    started = last["@server_starting"]
    if started:
        # 고친 판의 수치에 옛 판의 기록이 섞이지 않게 지금 떠 있는(마지막으로 켠) 서버만 먼저 센다.
        since = max(started)
        say(f" ── 마지막 서버 시작({since}) 이후만 ──")
        timings([r for r in records if str(r.get("time", ""))[:19] >= since])
    else:
        say(" 서버 시작 기록(server_starting)이 없어 마지막 시작 이후는 따로 세지 못한다")
    say(" ── 로그 전체 ──")
    timings(records)

    say(" 주요 사건(건수 · 최근 시각 5개)")
    for event in sorted(RARE):
        stamps = sorted(last["@" + event])
        if stamps:
            say(f"  {event} {len(stamps)}회 · {', '.join(stamps[-5:])}")
    say(" 경고·오류 이벤트 상위(slow_request·loop_stall·slow_write·write_wait 제외)")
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
    parser.add_argument(
        "--scenario",
        action="store_true",
        help="--watch 동안 화면(상단 상태·가져오기 탭·판단함·메일함)이 보내는 요청을 흉내 낸다",
    )
    parser.add_argument(
        "--browse", type=int, default=60, help="시나리오 마지막 몇 초 동안 메일함도 흉내 낼지(0이면 안 함)"
    )
    parser.add_argument(
        "--wait-build",
        type=int,
        nargs="?",
        const=3600,
        default=0,
        help="시나리오 전에 가져오기가 시작되기를 기다릴 최대 초(값 없이 주면 3600)",
    )
    parser.add_argument(
        "--ask",
        nargs="?",
        const=DEFAULT_QUESTION,
        default=None,
        help="시나리오 처음에 실제 질문 하나를 보낸다(LLM 호출, 끝나면 대화를 지움). 값을 주면 그 질문",
    )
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
        options = ScenarioOptions(args.browse, args.wait_build, args.ask) if args.scenario else None
        live(args.port, args.watch, options)
    say()
    logs(data_dir)

    out: Path = args.out or data_dir / "logs" / f"diag_web_hang_{datetime.now():%Y%m%d_%H%M%S}.txt"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(LINES) + "\n", encoding="utf-8")
    print(f"\n결과 저장: {out}")


if __name__ == "__main__":
    main()
