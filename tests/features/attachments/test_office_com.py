from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from mailmgr.features.attachments.adapters import office_com


@pytest.mark.parametrize("shared", [False, True])
def test_powerpoint_closes_only_our_document_and_restores_settings(
    monkeypatch: pytest.MonkeyPatch, shared: bool
) -> None:
    import win32com.client
    import win32process

    close = Mock()
    opened = Mock(return_value=SimpleNamespace(Slides=[], Close=close))
    quit_app = Mock()
    app = SimpleNamespace(
        AutomationSecurity=1,
        DisplayAlerts=2,
        HWND=123,
        Presentations=SimpleNamespace(Open=opened, Count=0),
        Quit=quit_app,
    )
    snapshots = iter([{42} if shared else set(), {42}])
    monkeypatch.setattr(office_com, "process_ids", lambda _: next(snapshots))
    monkeypatch.setattr(win32com.client, "GetActiveObject", lambda _: app)
    monkeypatch.setattr(win32com.client, "DispatchEx", lambda _: app)
    monkeypatch.setattr(win32process, "GetWindowThreadProcessId", lambda _: (0, 42))
    pids: list[tuple[int, bool]] = []
    got = office_com.read_document(Path("synthetic.ppt"), "powerpoint", lambda *v: pids.append(v))
    assert got.status == "empty"
    assert pids == [(42, not shared)]
    assert opened.call_args.kwargs == {"ReadOnly": True, "Untitled": False, "WithWindow": False}
    close.assert_called_once_with()
    assert quit_app.call_count == (0 if shared else 1)
    assert (app.AutomationSecurity, app.DisplayAlerts) == (1, 2)


@pytest.mark.parametrize("owned", [False, True])
def test_timeout_kills_only_owned_office_handle_and_child(
    monkeypatch: pytest.MonkeyPatch, owned: bool
) -> None:
    import win32api
    import win32event
    import win32process

    messages = [("pid", 42, owned)]
    pipe = SimpleNamespace(poll=lambda _: bool(messages), recv=lambda: messages.pop(0), close=Mock())
    child = SimpleNamespace(close=Mock())
    process = SimpleNamespace(
        start=Mock(),
        pid=123,
        is_alive=lambda: True,
        join=Mock(),
        terminate=Mock(),
        close=Mock(),
    )
    context = SimpleNamespace(Pipe=lambda **_: (pipe, child), Process=lambda **_: process)
    monkeypatch.setattr(office_com.mp, "get_context", lambda _: context)
    open_process, terminate, close_handle = Mock(return_value=999), Mock(), Mock()
    monkeypatch.setattr(win32api, "OpenProcess", open_process)
    monkeypatch.setattr(win32api, "CloseHandle", close_handle)
    monkeypatch.setattr(win32event, "WaitForSingleObject", lambda *_: 258)
    monkeypatch.setattr(win32process, "TerminateProcess", terminate)
    got = office_com.ComOfficeReader().read(Path("synthetic.ppt"), "powerpoint", 0.01)
    assert got.status == "failed"
    assert open_process.call_count == int(owned)
    assert terminate.call_count == int(owned)
    assert close_handle.call_count == int(owned)
    process.terminate.assert_called_once_with()


def test_supervisor_releases_ownership_when_powerpoint_gains_user_document(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import win32api
    import win32process

    messages = [
        ("pid", 42, True),
        ("pid", 42, False),
        ("result", office_com.Extracted("done", "text", "office-powerpoint")),
    ]
    pipe = SimpleNamespace(poll=lambda _: bool(messages), recv=lambda: messages.pop(0), close=Mock())
    child = SimpleNamespace(close=Mock())
    process = SimpleNamespace(
        start=Mock(),
        pid=123,
        is_alive=lambda: True,
        join=Mock(),
        terminate=Mock(),
        close=Mock(),
    )
    context = SimpleNamespace(Pipe=lambda **_: (pipe, child), Process=lambda **_: process)
    monkeypatch.setattr(office_com.mp, "get_context", lambda _: context)
    close_handle, terminate = Mock(), Mock()
    monkeypatch.setattr(win32api, "OpenProcess", lambda *_: 999)
    monkeypatch.setattr(win32api, "CloseHandle", close_handle)
    monkeypatch.setattr(win32process, "TerminateProcess", terminate)
    assert office_com.ComOfficeReader().read(Path("synthetic.ppt"), "powerpoint", 1).status == "done"
    close_handle.assert_called_once_with(999)
    terminate.assert_not_called()
