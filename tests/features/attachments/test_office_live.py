"""합성 문서만 사용하는 Office 옵트인 시험. Outlook·PST는 열지 않는다."""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from mailmgr.features.attachments.adapters.office_com import (
    PROGIDS,
    ComOfficeReader,
    installed,
    process_ids,
)
from mailmgr.features.attachments.adapters.sniff import sniff

pytestmark = pytest.mark.skipif(
    os.environ.get("MAILMGR_TEST_OFFICE") != "1" or sys.platform != "win32",
    reason="MAILMGR_TEST_OFFICE=1에서만 합성 Office 문서를 연다",
)


def make_document(path: Path, kind: str, *, password: bool = False) -> None:
    import pythoncom
    import win32com.client

    pythoncom.CoInitialize()
    app: Any = None
    document: Any = None
    saved: tuple[Any, Any] | None = None
    before = process_ids(kind)
    shared = kind == "powerpoint" and bool(before)
    try:
        app = (
            win32com.client.GetActiveObject(PROGIDS[kind])
            if shared
            else win32com.client.DispatchEx(PROGIDS[kind])
        )
        saved = app.AutomationSecurity, app.DisplayAlerts
        app.AutomationSecurity = 3
        app.DisplayAlerts = 1 if kind == "powerpoint" else 0
        if kind == "word":
            document = app.Documents.Add()
            document.Content.Text = "synthetic office word evidence"
            if password:
                document.Password = "test-only"  # noqa: S105 - 합성 암호 문서 생성 전용
            document.SaveAs2(
                str(path), FileFormat=16 if password else 0, Password="test-only" if password else ""
            )
        elif kind == "excel":
            document = app.Workbooks.Add()
            document.Worksheets(1).Cells(1, 1).Value = "synthetic office excel evidence"
            document.SaveAs(str(path), FileFormat=56)
        else:
            document = app.Presentations.Add(WithWindow=False)
            slide = document.Slides.Add(1, 12)
            slide.Shapes.AddTextbox(
                1, 0, 0, 400, 100
            ).TextFrame.TextRange.Text = "synthetic office powerpoint evidence"
            document.SaveAs(str(path), FileFormat=1)
            slide = None
    finally:
        if document is not None:
            document.Close() if kind == "powerpoint" else document.Close(False)
            document = None
        if app is not None:
            if saved is not None:
                app.AutomationSecurity, app.DisplayAlerts = saved
            if not shared:
                app.Quit()
        document = app = None
        pythoncom.CoUninitialize()
        if not shared:
            deadline = time.monotonic() + 10
            while process_ids(kind) - before and time.monotonic() < deadline:
                time.sleep(0.1)


@pytest.mark.timing
@pytest.mark.parametrize("kind,ext", [("word", "doc"), ("excel", "xls"), ("powerpoint", "ppt")])
def test_legacy_office_roundtrip_has_no_new_process(tmp_path: Path, kind: str, ext: str) -> None:
    if not installed()[kind]:
        pytest.skip("Office 미설치")
    before = process_ids(kind)
    path = tmp_path / ("synthetic." + ext)
    make_document(path, kind)
    assert sniff(path.read_bytes()) == ext
    result = ComOfficeReader().read(path, kind, 30)
    assert result.status == "done"
    assert f"synthetic office {kind} evidence" in result.text
    assert process_ids(kind) == before


@pytest.mark.timing
def test_password_docx_returns_protected_without_dialog(tmp_path: Path) -> None:
    path = tmp_path / "protected.docx"
    before = process_ids("word")
    make_document(path, "word", password=True)
    assert sniff(path.read_bytes()) == "encrypted_ooxml"
    start = time.monotonic()
    got = ComOfficeReader().read(path, "word", 30)
    assert got.status == "protected"
    assert time.monotonic() - start < 30
    assert process_ids("word") == before


def test_user_powerpoint_stays_open(tmp_path: Path) -> None:
    import pythoncom
    import win32com.client

    path = tmp_path / "shared.ppt"
    make_document(path, "powerpoint")
    pythoncom.CoInitialize()
    created = not process_ids("powerpoint")
    app = (
        win32com.client.DispatchEx(PROGIDS["powerpoint"])
        if created
        else win32com.client.GetActiveObject(PROGIDS["powerpoint"])
    )
    document = app.Presentations.Add(WithWindow=False)
    try:
        document.Slides.Add(1, 12)
        before = process_ids("powerpoint")
        count = app.Presentations.Count
        security, alerts = app.AutomationSecurity, app.DisplayAlerts
        got = ComOfficeReader().read(path, "powerpoint", 30)
        assert got.status == "done"
        assert process_ids("powerpoint") == before
        assert app.Presentations.Count == count
        assert (app.AutomationSecurity, app.DisplayAlerts) == (security, alerts)
    finally:
        document.Saved = True
        document.Close()
        if created:
            app.Quit()
        document = app = None
        pythoncom.CoUninitialize()
