"""Office COM은 격리 프로세스에서만 실행한다. 문서 저장 API는 호출하지 않는다."""

from __future__ import annotations

import csv
import io
import multiprocessing as mp
import os
import subprocess
import sys
import time
from contextlib import suppress
from multiprocessing.connection import Connection
from pathlib import Path
from typing import Any

from mailmgr.features.attachments.adapters.extract import Extracted, _cell, _done
from mailmgr.features.attachments.domain.rules import md_table, trim_grid

PROGIDS = {"word": "Word.Application", "excel": "Excel.Application", "powerpoint": "PowerPoint.Application"}
FAKE_PASSWORD = "mailmgr-never-unlock-7e95"  # noqa: S105 - 사용자 암호를 사용하지 않는 대화상자 억제용


def installed() -> dict[str, bool]:
    result = dict.fromkeys(PROGIDS, False)
    if sys.platform != "win32":
        return result
    import winreg

    for app, progid in PROGIDS.items():
        try:
            with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, progid + r"\CLSID"):
                result[app] = True
        except OSError:
            pass
    return result


def process_ids(app: str) -> set[int]:
    """Office 실행 전 PID를 기록해 기존 사용자 프로세스의 소유권을 얻지 않는다."""
    names = {"word": "winword.exe", "excel": "excel.exe", "powerpoint": "powerpnt.exe"}
    command = Path(os.environ.get("SYSTEMROOT", r"C:\Windows")) / "System32" / "tasklist.exe"
    output = subprocess.run(  # noqa: S603 - 고정된 OS 명령, 앱 이름은 상수 목록에서만 선택
        [str(command), "/FO", "CSV", "/NH", "/FI", "IMAGENAME eq " + names[app]],
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
        creationflags=subprocess.CREATE_NO_WINDOW,
    ).stdout
    return {
        int(row[1])
        for row in csv.reader(io.StringIO(output))
        if len(row) >= 2 and row[0].lower() == names[app]
    }


def _shapes(shapes: Any) -> list[str]:
    parts: list[str] = []
    for shape in shapes:
        if shape.HasTextFrame and shape.TextFrame.HasText:
            parts.append(str(shape.TextFrame.TextRange.Text))
        if shape.HasTable:
            table = shape.Table
            parts.append(
                md_table(
                    trim_grid(
                        [
                            [
                                str(table.Cell(r, c).Shape.TextFrame.TextRange.Text)
                                for c in range(1, table.Columns.Count + 1)
                            ]
                            for r in range(1, table.Rows.Count + 1)
                        ]
                    )
                )
            )
        if shape.Type == 6:  # msoGroup
            parts.extend(_shapes(shape.GroupItems))
    return parts


def _text(document: Any, kind: str) -> str:
    if kind == "word":
        # Content에 표도 포함되지만 셀 경계 제어 문자는 Markdown 표로 치환한다.
        parts = [str(document.Content.Text).replace("\r", "\n").replace("\x07", "\t")]
        for table in document.Tables:
            rows = [[str(c.Range.Text).rstrip("\r\x07") for c in row.Cells] for row in table.Rows]
            parts.append(md_table(trim_grid(rows)))
        return "\n\n".join(parts)
    if kind == "excel":
        parts = []
        for sheet in document.Worksheets:
            values = sheet.UsedRange.Value
            if not isinstance(values, tuple):
                values = ((values,),)
            grid = trim_grid([[_cell(v) for v in row] for row in values])
            if grid:
                parts.append(f"## {sheet.Name}\n\n{md_table(grid)}")
        return "\n\n".join(parts)
    parts = []
    for number, slide in enumerate(document.Slides, 1):
        lines = _shapes(slide.Shapes)
        # 스피커 노트 본문만 읽어 페이지 번호·슬라이드 복제 텍스트를 제외한다.
        for shape in slide.NotesPage.Shapes:
            if shape.Type == 14 and shape.PlaceholderFormat.Type == 2 and shape.HasTextFrame:
                lines.append("발표자 노트: " + str(shape.TextFrame.TextRange.Text))
        parts.append(f"## 슬라이드 {number}\n\n" + "\n\n".join(lines))
    return "\n\n".join(parts)


def read_document(path: Path, kind: str, notify: Any) -> Extracted:
    """실행 스레드에서 호출한다. notify(pid,owned)는 열기 전에 부모에게 소유권을 알린다."""
    import pythoncom
    import win32com.client
    import win32process

    pythoncom.CoInitialize()
    app = document = probe = None
    owned = False
    saved: dict[str, Any] = {}
    try:
        before = process_ids(kind)
        if kind == "powerpoint" and before:
            # 기존 앱을 얻지 못하면 새 인스턴스를 만들거나 종료하지 않고 실패한다.
            app = win32com.client.GetActiveObject(PROGIDS[kind])
        else:
            app = win32com.client.DispatchEx(PROGIDS[kind])  # type: ignore[no-untyped-call]
            owned = kind != "powerpoint"  # 단일 인스턴스 앱은 PID 확인 전 소유권을 얻지 않는다.
        # PowerPoint는 Visible=False를 지원하지 않는다. 문서만 WithWindow=False로 연다.
        for name, value in (("AutomationSecurity", 3), ("DisplayAlerts", 1 if kind == "powerpoint" else 0)):
            saved[name] = getattr(app, name)
            setattr(app, name, value)
        if kind != "powerpoint":
            app.Visible = False
        if kind == "powerpoint":
            # PowerPoint에는 Application.Hwnd가 없다. 단일 인스턴스 PID를 확인한다.
            active = process_ids(kind)
            if len(active) != 1:
                raise RuntimeError("OfficeProcessIdentityUncertain")
            pid = next(iter(active))
        elif kind == "word":
            # Word.Application에는 HWND가 없다. 빈 비표시 창으로 PID를 얻은 뒤 바로 닫는다.
            probe = app.Documents.Add(Visible=False)
            hwnd = probe.Windows(1).Hwnd
            pid = win32process.GetWindowThreadProcessId(int(hwnd))[1]
        else:
            pid = win32process.GetWindowThreadProcessId(int(app.Hwnd))[1]
        owned = pid not in before and not (kind == "powerpoint" and before)
        if kind == "powerpoint" and app.Presentations.Count:
            owned = False
        notify(pid, owned)
        if probe is not None:
            probe.Close(False)
            probe = None
        if kind == "word":
            saved["Options.UpdateLinksAtOpen"] = app.Options.UpdateLinksAtOpen
            app.Options.UpdateLinksAtOpen = False
            document = app.Documents.Open(
                FileName=str(path),
                ConfirmConversions=False,
                ReadOnly=True,
                AddToRecentFiles=False,
                PasswordDocument=FAKE_PASSWORD,
                PasswordTemplate=FAKE_PASSWORD,
                WritePasswordDocument=FAKE_PASSWORD,
                WritePasswordTemplate=FAKE_PASSWORD,
                Revert=False,
                Visible=False,
                OpenAndRepair=False,
                NoEncodingDialog=True,
            )
        elif kind == "excel":
            app.AskToUpdateLinks = False
            app.EnableEvents = False
            document = app.Workbooks.Open(
                Filename=str(path),
                UpdateLinks=0,
                ReadOnly=True,
                Password=FAKE_PASSWORD,
                WriteResPassword=FAKE_PASSWORD,
                IgnoreReadOnlyRecommended=True,
                Notify=False,
                AddToMru=False,
            )
        else:
            # PowerPoint의 COM Open은 별도 Password 인자가 없어 파일명 암호 문법을 쓴다.
            document = app.Presentations.Open(
                str(path) + "::" + FAKE_PASSWORD + "::", ReadOnly=True, Untitled=False, WithWindow=False
            )
        return _done(_text(document, kind), "office-" + kind)
    except Exception as exc:
        # 원문이 섞이는 COM 예외 문자열은 프로세스 경계 밖으로 보내지 않는다.
        message = str(exc).lower()
        protected = any(word in message for word in ("password", "암호", "비밀번호"))
        return Extracted("protected" if protected else "failed", "", "office-" + kind)
    finally:
        if probe is not None:
            with suppress(Exception):
                probe.Close(False)
        if document is not None:
            with suppress(Exception):
                if kind == "powerpoint":
                    document.Close()
                else:
                    document.Close(False)
            document = None
        if app is not None:
            for name, value in saved.items():
                with suppress(Exception):
                    if name == "Options.UpdateLinksAtOpen":
                        app.Options.UpdateLinksAtOpen = value
                    else:
                        setattr(app, name, value)
            if owned:
                with suppress(Exception):
                    if kind != "powerpoint" or app.Presentations.Count == 0:
                        app.Quit()
                    else:
                        # 처리 중 사용자가 새 프레젠테이션을 열었으면 부모도 종료 권한을 놓는다.
                        notify(pid, False)
        probe = document = app = None
        pythoncom.CoUninitialize()


def _child(pipe: Connection, path: str, app: str) -> None:
    try:
        result = read_document(Path(path), app, lambda pid, owned: pipe.send(("pid", pid, owned)))
        pipe.send(("result", result))
    finally:
        pipe.close()


class ComOfficeReader:
    def available(self) -> dict[str, bool]:
        return installed()

    def read(self, path: Path, app: str, timeout: float) -> Extracted:
        import win32api
        import win32event
        import win32process

        context = mp.get_context("spawn")
        parent, child = context.Pipe(duplex=False)
        process = context.Process(target=_child, args=(child, str(path), app), daemon=True)
        handle = None
        result = Extracted("failed", "", "office-" + app)
        deadline = time.monotonic() + timeout
        received = False
        try:
            process.start()
            child.close()
            while time.monotonic() < deadline:
                if parent.poll(min(0.1, max(0, deadline - time.monotonic()))):
                    try:
                        item = parent.recv()
                    except EOFError:
                        break
                    if item[0] == "pid":
                        if handle is not None:
                            win32api.CloseHandle(handle)
                            handle = None
                        if item[2]:
                            # 핸들을 유지하므로 종료 시 PID 재사용으로 다른 앱을 죽이지 않는다.
                            handle = win32api.OpenProcess(0x100001, False, item[1])
                    elif item[0] == "result":
                        result = item[1]
                        received = True
                        break
                if not process.is_alive():
                    break
        finally:
            if handle is not None:
                if win32event.WaitForSingleObject(handle, 1000) == 258:
                    win32process.TerminateProcess(handle, 1)
                    win32event.WaitForSingleObject(handle, 5000)
                win32api.CloseHandle(handle)
            if process.pid is not None:
                process.join(1)
                if process.is_alive():
                    process.terminate()
                    process.join(5)
                process.close()
            child.close()
            parent.close()
        if not received and time.monotonic() >= deadline:
            result.failure_reason = "timeout"
        return result
