"""Windows 알림(등재 판정 설계 "아침 알림"). PowerShell로 `Windows.UI.Notifications`를 부른다.

메일 내용은 넣지 않고 판단 요청 개수만 담는다. 별도 패키지가 필요 없다.
"""

from __future__ import annotations

import base64
import subprocess
import sys
from collections.abc import Callable
from xml.sax.saxutils import escape, quoteattr

# 등록 없이 알림을 띄울 수 있는 Windows PowerShell의 앱 ID
POWERSHELL_APP_ID = r"{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe"

Runner = Callable[[list[str]], int]


def toast_xml(title: str, body: str, url: str) -> str:
    return (
        f'<toast activationType="protocol" launch={quoteattr(url)}>'
        '<visual><binding template="ToastGeneric">'
        f"<text>{escape(title)}</text><text>{escape(body)}</text>"
        "</binding></visual></toast>"
    )


def toast_script(title: str, body: str, url: str) -> str:
    xml = toast_xml(title, body, url).replace("'", "''")
    return (
        "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications,"
        " ContentType=WindowsRuntime] | Out-Null\n"
        "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType=WindowsRuntime]"
        " | Out-Null\n"
        "$doc = New-Object Windows.Data.Xml.Dom.XmlDocument\n"
        f"$doc.LoadXml('{xml}')\n"
        "$toast = [Windows.UI.Notifications.ToastNotification]::new($doc)\n"
        f"[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('{POWERSHELL_APP_ID}')"
        ".Show($toast)\n"
    )


def _run(cmd: list[str]) -> int:
    return subprocess.run(  # noqa: S603 - 앱이 만드는 고정 PowerShell 명령
        cmd,
        capture_output=True,
        check=False,
        timeout=60,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).returncode


def show_toast(title: str, body: str, url: str, run: Runner = _run) -> bool:
    """알림을 띄운다. Windows가 아니거나 실패하면 False."""
    if sys.platform != "win32" and run is _run:
        return False
    encoded = base64.b64encode(toast_script(title, body, url).encode("utf-16-le")).decode()
    cmd = [
        "powershell.exe",
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-EncodedCommand",
        encoded,
    ]
    return run(cmd) == 0
