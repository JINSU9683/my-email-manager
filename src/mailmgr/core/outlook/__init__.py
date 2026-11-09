"""Outlook 수명 관리(ADR-0004 "Outlook 자동 실행 규칙"을 한곳에서 지킨다).

- 실행 중인 Outlook에 붙기만 하는 경우(1시간 작업)와 창 없이 띄우는 경우(02:00 작업, "지금 동기화")를 나눈다.
  업무 중 사용자가 끈 Outlook을 임의로 다시 켜지 않는다.
- 기동 직후의 RPC 거절(`RPC_E_SERVERCALL_RETRYLATER` 등)과 동적 디스패치 `AttributeError`는 재시도한다(PoC-3).
- 5분 안에 응답이 없으면 실패로 본다(프로필 선택·암호 창 등).
- 앱이 띄운 Outlook이고 그사이 사용자가 창을 열지 않았을 때만 작업 뒤 닫는다.
- COM은 소량 증분 읽기·승인된 초안 저장·자동 실행에만 쓴다. 대량 순회는 하지 않는다.
"""

from __future__ import annotations

import subprocess
import sys
import time
from collections.abc import Callable
from types import TracebackType
from typing import Any

RPC_RETRY = (-2147417846, -2147418111)  # RPC_E_SERVERCALL_RETRYLATER, RPC_E_CALL_REJECTED
LAUNCH_TIMEOUT_S = 300
RETRY_ATTEMPTS = 4
RETRY_INTERVAL_S = 15 * 60


class OutlookUnavailableError(RuntimeError):
    """Outlook에 붙거나 띄우지 못했다(꺼져 있음, 5분 무응답, COM 오류)."""


def outlook_running() -> bool:
    if sys.platform != "win32":
        return False
    out = subprocess.run(
        ["tasklist", "/FI", "IMAGENAME eq OUTLOOK.EXE", "/NH"],  # noqa: S607 - Windows 기본 명령
        capture_output=True,
        text=True,
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout
    return "OUTLOOK.EXE" in out.upper()


def com_retry[T](fn: Callable[[], T], *, timeout: float = LAUNCH_TIMEOUT_S, pause: float = 0.5) -> T:
    """기동 직후의 일시적인 COM 거절을 시간 제한 안에서 다시 시도한다."""
    import pywintypes

    deadline = time.monotonic() + timeout
    while True:
        try:
            return fn()
        except pywintypes.com_error as exc:
            if exc.args[0] not in RPC_RETRY or time.monotonic() > deadline:  # args[0]은 HRESULT
                raise
        except AttributeError:
            if time.monotonic() > deadline:
                raise
        time.sleep(pause)


class OutlookSession:
    """COM 연결 하나. `with`로 쓰고, 끝나면 규칙에 따라 Outlook을 닫거나 그대로 둔다."""

    def __init__(self, app: Any, namespace: Any, started_by_us: bool) -> None:
        self.app = app
        self.namespace = namespace
        self.started_by_us = started_by_us

    @classmethod
    def attach(cls) -> OutlookSession:
        """실행 중인 Outlook에만 붙는다. 꺼져 있으면 띄우지 않고 실패한다(1시간 작업)."""
        if not outlook_running():
            raise OutlookUnavailableError("Outlook이 실행 중이 아니다")
        return cls._connect(started_by_us=False, timeout=60)

    @classmethod
    def launch(cls, timeout: float = LAUNCH_TIMEOUT_S) -> OutlookSession:
        """필요하면 창 없이 띄운다(02:00 작업, 사용자의 "지금 동기화")."""
        return cls._connect(started_by_us=not outlook_running(), timeout=timeout)

    @classmethod
    def _connect(cls, *, started_by_us: bool, timeout: float) -> OutlookSession:
        import pythoncom
        import pywintypes
        import win32com.client

        pythoncom.CoInitialize()
        try:
            app = com_retry(lambda: win32com.client.Dispatch("Outlook.Application"), timeout=timeout)
            ns = com_retry(lambda: app.GetNamespace("MAPI"), timeout=timeout)
            com_retry(lambda: ns.Stores.Count, timeout=timeout)
        except (pywintypes.com_error, AttributeError) as exc:
            pythoncom.CoUninitialize()
            raise OutlookUnavailableError(f"Outlook 연결 실패: {exc}") from exc
        return cls(app, ns, started_by_us)

    def __enter__(self) -> OutlookSession:
        return self

    def __exit__(
        self, et: type[BaseException] | None, ev: BaseException | None, tb: TracebackType | None
    ) -> None:
        self.close()

    def close(self) -> None:
        import pythoncom

        try:
            if self.started_by_us and self.app.Explorers.Count == 0 and self.app.Inspectors.Count == 0:
                self.app.Quit()
        finally:
            self.namespace = None
            self.app = None
            pythoncom.CoUninitialize()


def launch_with_retries[T](
    launch: Callable[[], T],
    *,
    attempts: int = RETRY_ATTEMPTS,
    interval: float = RETRY_INTERVAL_S,
    sleep: Callable[[float], None] = time.sleep,
) -> T:
    """띄우기를 15분 간격으로 최대 4회 시도한다. 모두 실패하면 마지막 오류를 올린다(호출한 쪽이 PST로
    대체)."""
    last: Exception | None = None
    for i in range(attempts):
        try:
            return launch()
        except OutlookUnavailableError as exc:
            last = exc
            if i + 1 < attempts:
                sleep(interval)
    raise last or OutlookUnavailableError("시도 횟수가 0이다")
