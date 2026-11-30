"""Windows 작업 XML과 schtasks 어댑터. 암호·키·메일은 작업 정의에 넣지 않는다."""

from __future__ import annotations

import csv
import getpass
import hashlib
import io
import os
import re
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from mailmgr.app.config import Settings

TASK_KINDS = ("hourly", "nightly", "morning")
# 기본 `mailmgr`, 시험 전용 `mailmgr-test-…`, 기본이 아닌 데이터 폴더 `mailmgr-d<경로 해시 8자리>`.
PREFIX_PATTERN = r"mailmgr(?:-test-[a-zA-Z0-9-]+|-d[0-9a-f]{8})?"
NS = "http://schemas.microsoft.com/windows/2004/02/mit/task"
PROJECT_DIR = Path(__file__).resolve().parents[4]


def validate_morning(value: str) -> None:
    if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", value):
        raise ValueError("아침 알림 시각은 HH:MM 형식으로 입력하세요")


def task_xml(
    kind: str,
    settings: Settings,
    *,
    project_dir: Path = PROJECT_DIR,
    user: str | None = None,
    morning: str = "08:30",
    prefix: str = "mailmgr",
    now: datetime | None = None,
) -> str:
    validate_morning(morning)
    if kind not in TASK_KINDS or not re.fullmatch(PREFIX_PATTERN, prefix):
        raise ValueError("지원하지 않는 작업 이름")
    at = now or datetime.now()
    task = ET.Element("Task", {"version": "1.2", "xmlns": NS})

    def child(parent: ET.Element, name: str, value: str | None = None, **attributes: str) -> ET.Element:
        element = ET.SubElement(parent, name, attributes)
        element.text = value
        return element

    info = child(task, "RegistrationInfo")
    child(info, "URI", f"\\{prefix}-{kind}")
    triggers = child(task, "Triggers")
    trigger = child(triggers, "TimeTrigger" if kind == "hourly" else "CalendarTrigger")
    if kind == "hourly":
        repetition = child(trigger, "Repetition")
        child(repetition, "Interval", "PT1H")
        child(repetition, "StopAtDurationEnd", "false")
        start = (at + timedelta(hours=1)).replace(minute=0, second=0, microsecond=0)
    else:
        hour, minute = map(int, (morning if kind == "morning" else "02:00").split(":"))
        start = at.replace(hour=hour, minute=minute, second=0, microsecond=0)
    child(trigger, "StartBoundary", start.isoformat())
    child(trigger, "Enabled", "true")
    if kind != "hourly":
        child(child(trigger, "ScheduleByDay"), "DaysInterval", "1")
    principal = child(child(task, "Principals"), "Principal", id="User")
    account = (
        user or (f"{os.environ['USERDOMAIN']}\\" if os.environ.get("USERDOMAIN") else "") + getpass.getuser()
    )
    child(principal, "UserId", account)
    child(principal, "LogonType", "InteractiveToken")
    child(principal, "RunLevel", "LeastPrivilege")
    options = child(task, "Settings")
    for name, value in {
        "MultipleInstancesPolicy": "IgnoreNew",
        "DisallowStartIfOnBatteries": "false",
        "StopIfGoingOnBatteries": "false",
        "StartWhenAvailable": "false" if kind == "hourly" else "true",
        "ExecutionTimeLimit": {"hourly": "PT50M", "nightly": "PT6H", "morning": "PT5M"}[kind],
        "Enabled": "true",
    }.items():
        child(options, name, value)
    action = child(child(task, "Actions", Context="User"), "Exec")
    child(action, "Command", str(project_dir / ".venv/Scripts/pythonw.exe"))
    arguments = ["-m", "mailmgr.app.cli", *(["notify"] if kind == "morning" else ["run", kind])]
    if settings.data_dir.resolve() != Settings().data_dir.resolve():
        arguments.extend(["--data-dir", str(settings.data_dir.resolve())])
    arguments.extend(["--config-dir", str(settings.config_dir.resolve())])
    child(action, "Arguments", subprocess.list2cmdline(arguments))
    child(action, "WorkingDirectory", str(project_dir))
    return '<?xml version="1.0" encoding="UTF-16"?>\n' + ET.tostring(task, encoding="unicode")


def default_prefix(settings: Settings) -> str:
    """기본 데이터 폴더는 `mailmgr`, 다른 데이터 폴더는 경로에서 만든 꼬리표를 붙인다.

    시험·평가용 데이터 폴더에서 일정을 등록해도 실제 설치의 작업(`/F`로 덮어씀)을 바꾸지 않게 한다
    (2026-11-26 파일럿 e2e). 같은 폴더는 늘 같은 이름이라 해제·상태 조회가 등록한 작업을 찾는다.
    """
    folder = settings.data_dir.resolve()
    if folder == Settings().data_dir.resolve():
        return "mailmgr"
    return "mailmgr-d" + hashlib.sha256(str(folder).casefold().encode("utf-8")).hexdigest()[:8]


class TaskScheduler:
    def __init__(
        self,
        settings: Settings,
        *,
        prefix: str | None = None,
        run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    ) -> None:
        prefix = prefix or default_prefix(settings)
        if not re.fullmatch(PREFIX_PATTERN, prefix):
            raise ValueError("지원하지 않는 작업 이름")
        self.settings, self.prefix, self.run = settings, prefix, run

    def _command(self, arguments: list[str]) -> subprocess.CompletedProcess[str]:
        return self.run(
            [str(Path(os.environ.get("SYSTEMROOT", r"C:\Windows")) / "System32/schtasks.exe"), *arguments],
            capture_output=True,
            text=True,
            errors="replace",
            check=False,
            timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )

    def register(self, morning: str = "08:30") -> list[dict[str, Any]]:
        validate_morning(morning)
        results = []
        with tempfile.TemporaryDirectory(prefix="mailmgr-tasks-") as directory:
            for kind in TASK_KINDS:
                path = Path(directory) / f"{kind}.xml"
                path.write_text(
                    task_xml(kind, self.settings, morning=morning, prefix=self.prefix), encoding="utf-16"
                )
                results.append(
                    self._mutate(kind, ["/Create", "/TN", f"{self.prefix}-{kind}", "/XML", str(path), "/F"])
                )
        return results

    def unregister(self) -> list[dict[str, Any]]:
        return [self._mutate(kind, ["/Delete", "/TN", f"{self.prefix}-{kind}", "/F"]) for kind in TASK_KINDS]

    def _mutate(self, kind: str, args: list[str]) -> dict[str, Any]:
        try:
            ok = self._command(args).returncode == 0
        except (OSError, subprocess.SubprocessError):
            ok = False
        return {
            "kind": kind,
            "name": f"{self.prefix}-{kind}",
            "ok": ok,
            "detail": "완료" if ok else "작업을 변경하지 못했습니다. 작업 스케줄러와 계정 권한을 확인하세요.",
        }

    def status(self) -> list[dict[str, Any]]:
        items = []
        for kind in TASK_KINDS:
            name = f"{self.prefix}-{kind}"
            item: dict[str, Any] = {
                "kind": kind,
                "name": name,
                "registered": False,
                "next_run": None,
                "last_run": None,
                "last_result": None,
            }
            try:
                output = self._command(["/Query", "/TN", name, "/FO", "CSV", "/V", "/NH"])
                rows = list(csv.reader(io.StringIO(output.stdout)))
                if output.returncode == 0 and rows and len(rows[0]) >= 7:
                    # /V CSV의 열 순서는 Windows 표시 언어와 무관하다. 헤더는 번역되므로 /NH를 쓴다.
                    row = rows[0]
                    item.update(registered=True, next_run=row[2], last_run=row[5], last_result=row[6])
                elif output.returncode == 1:
                    # schtasks는 작업이 없으면 1로 끝난다. 다른 코드는 조회 실패라 따로 알린다.
                    item["detail"] = "미등록"
                else:
                    item["detail"] = f"조회하지 못했습니다(코드 {output.returncode})"
            except (OSError, subprocess.SubprocessError, csv.Error):
                item["detail"] = "작업 스케줄러를 조회하지 못했습니다."
            items.append(item)
        return items
