from __future__ import annotations

import csv
import io
import os
import subprocess
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path

import pytest

from mailmgr.app.config import Settings


@pytest.mark.parametrize(
    "kind,limit,available",
    [("hourly", "PT50M", "false"), ("nightly", "PT6H", "true"), ("morning", "PT5M", "true")],
)
def test_task_xml(kind: str, limit: str, available: str, tmp_path: Path) -> None:
    from mailmgr.app.build.scheduler import task_xml

    root = ET.fromstring(  # noqa: S314 - 이 시험에서 생성한 XML만 파싱
        task_xml(
            kind,
            Settings(data_dir=tmp_path / "메일 데이터"),
            project_dir=tmp_path / "앱 폴더",
            user="DOMAIN\\user",
            morning="09:15",
            now=datetime(2026, 11, 9, 12, 20),
        )
    )
    ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}

    def value(path: str) -> str | None:
        return root.findtext(path, namespaces=ns)

    assert value("t:Principals/t:Principal/t:LogonType") == "InteractiveToken"
    assert value("t:Principals/t:Principal/t:RunLevel") == "LeastPrivilege"
    assert value("t:Settings/t:MultipleInstancesPolicy") == "IgnoreNew"
    assert value("t:Settings/t:ExecutionTimeLimit") == limit
    assert value("t:Settings/t:StartWhenAvailable") == available
    assert value("t:Settings/t:DisallowStartIfOnBatteries") == "false"
    assert value("t:Settings/t:StopIfGoingOnBatteries") == "false"
    assert value("t:Actions/t:Exec/t:Command") == str(tmp_path / "앱 폴더/.venv/Scripts/pythonw.exe")
    arguments = value("t:Actions/t:Exec/t:Arguments") or ""
    assert "-m mailmgr.app.cli" in arguments
    assert "--data-dir" in arguments
    assert "notify" in arguments if kind == "morning" else f"run {kind}" in arguments
    if kind == "hourly":
        assert value("t:Triggers/t:TimeTrigger/t:Repetition/t:Interval") == "PT1H"
    else:
        assert value("t:Triggers/t:CalendarTrigger/t:StartBoundary").endswith(
            "09:15:00" if kind == "morning" else "02:00:00"
        )
    assert root.find("t:RegistrationInfo/t:URI", ns).text == f"\\mailmgr-{kind}"


def test_schtasks_register_query_delete(tmp_path: Path) -> None:
    from mailmgr.app.build.scheduler import TaskScheduler

    commands: list[list[str]] = []

    def fake(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        commands.append(args)
        if "/Create" in args:
            path = Path(args[args.index("/XML") + 1])
            assert "InteractiveToken" in path.read_text(encoding="utf-16")
        out = io.StringIO()
        csv.writer(out).writerow(
            ["PC", "\\mailmgr-hourly", "2026-11-09 14:00", "준비", "대화형", "2026-11-09 13:00", "0"]
        )
        return subprocess.CompletedProcess(args, 0, out.getvalue(), "")

    scheduler = TaskScheduler(Settings(data_dir=tmp_path), run=fake)
    result = scheduler.register("09:15")
    assert len(result) == 3 and all(item["ok"] for item in result)
    statuses = scheduler.status()
    assert statuses[0]["registered"] is True
    assert statuses[0]["next_run"] == "2026-11-09 14:00"
    assert statuses[0]["last_run"] == "2026-11-09 13:00"
    assert statuses[0]["last_result"] == "0"
    scheduler.unregister()
    assert len(commands) == 9
    assert all(args[0].lower().endswith("schtasks.exe") for args in commands)
    assert all("/F" in args for args in commands if "/Create" in args or "/Delete" in args)


def test_task_names_are_separate_per_data_dir_and_unchanged_for_default(tmp_path: Path) -> None:
    from mailmgr.app.build.scheduler import TaskScheduler

    names: list[str] = []

    def fake(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        names.append(args[args.index("/TN") + 1])
        return subprocess.CompletedProcess(args, 0, "", "")

    TaskScheduler(Settings(), run=fake).register()
    TaskScheduler(Settings(data_dir=tmp_path / "a"), run=fake).register()
    TaskScheduler(Settings(data_dir=tmp_path / "a"), run=fake).unregister()
    TaskScheduler(Settings(data_dir=tmp_path / "b"), run=fake).register()

    default, first, again, other = names[0:3], names[3:6], names[6:9], names[9:12]
    assert default == ["mailmgr-hourly", "mailmgr-nightly", "mailmgr-morning"]
    assert first == again  # 같은 데이터 폴더는 늘 같은 이름(해제가 등록한 작업을 찾는다)
    assert not set(first) & set(default) and not set(first) & set(other)
    assert all(
        name.startswith("mailmgr-") and name.endswith(("-hourly", "-nightly", "-morning")) for name in first
    )


def test_default_task_uses_default_data_dir_and_morning_time() -> None:
    from mailmgr.app.build.scheduler import task_xml

    xml = task_xml("morning", Settings(), user="test-user", now=datetime(2026, 11, 9, 0, 0))
    assert "2026-11-09T08:30:00" in xml
    assert "--data-dir" not in xml
    assert "<Password>" not in xml


def test_scheduler_reports_partial_failure_and_validates_time(tmp_path: Path) -> None:
    from mailmgr.app.build.scheduler import TaskScheduler

    def fail(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args, 1, "", "access denied: potentially sensitive")

    scheduler = TaskScheduler(Settings(data_dir=tmp_path), run=fail)
    assert not any(item["ok"] for item in scheduler.register())
    assert "potentially sensitive" not in str(scheduler.status())
    with pytest.raises(ValueError):
        scheduler.register("25:00")


def test_scheduled_helpers_do_not_open_console_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    from mailmgr.core import outlook
    from mailmgr.features.triage.adapters import toast

    flags: list[int] = []

    def fake(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        flags.append(kwargs.get("creationflags", 0))
        return subprocess.CompletedProcess(args, 0, "OUTLOOK.EXE", "")

    monkeypatch.setattr(subprocess, "run", fake)
    monkeypatch.setattr(outlook.sys, "platform", "win32")
    monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    assert outlook.outlook_running()
    assert toast._run(["powershell.exe"]) == 0
    assert flags == [0x08000000, 0x08000000]


@pytest.mark.skipif(
    os.environ.get("MAILMGR_TEST_SCHEDULER") != "1", reason="실제 작업 스케줄러는 명시적으로만 시험"
)
def test_live_scheduler_uses_test_names_and_cleans_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mailmgr.app.build import scheduler as module
    from mailmgr.app.build.scheduler import TaskScheduler

    original = module.task_xml

    def disabled(*args: object, **kwargs: object) -> str:
        # 실제 등록 시험은 작업을 비활성화해서 Outlook·모델·알림을 실행하지 않는다.
        return original(*args, **kwargs).replace("<Enabled>true</Enabled>", "<Enabled>false</Enabled>")

    monkeypatch.setattr(module, "task_xml", disabled)

    scheduler = TaskScheduler(Settings(data_dir=tmp_path), prefix=f"mailmgr-test-{uuid.uuid4().hex}")
    try:
        assert all(item["ok"] for item in scheduler.register())
        assert all(item["registered"] for item in scheduler.status())
    finally:
        assert all(item["ok"] for item in scheduler.unregister())
    assert not any(item["registered"] for item in scheduler.status())


def test_status_tells_missing_task_from_query_failure(tmp_path: Path) -> None:
    from mailmgr.app.build.scheduler import TaskScheduler

    def fake(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        # schtasks /Query: 작업이 없으면 종료 코드 1, 그 밖의 실패는 다른 코드.
        code = 1 if args[args.index("/TN") + 1].endswith("hourly") else 5
        return subprocess.CompletedProcess(args, code, "", "오류")

    statuses = {item["kind"]: item for item in TaskScheduler(Settings(data_dir=tmp_path), run=fake).status()}
    assert statuses["hourly"]["registered"] is False and statuses["hourly"]["detail"] == "미등록"
    assert statuses["nightly"]["detail"] == "조회하지 못했습니다(코드 5)"
