from types import SimpleNamespace

import pytest

from mailmgr.core.outlook import OutlookSession


@pytest.mark.parametrize(
    ("started", "explorers", "inspectors", "quits"),
    [(True, 0, 0, 1), (False, 0, 0, 0), (True, 1, 0, 0), (True, 0, 1, 0)],
)
def test_only_background_outlook_started_by_app_is_closed(
    monkeypatch: pytest.MonkeyPatch, started: bool, explorers: int, inspectors: int, quits: int
) -> None:
    """수집 수용 기준: 앱이 띄운 Outlook은 사용자가 창을 열지 않았으면 닫는다."""
    import pythoncom

    calls: list[str] = []
    monkeypatch.setattr(pythoncom, "CoUninitialize", lambda: calls.append("uninitialize"))
    app = SimpleNamespace(
        Explorers=SimpleNamespace(Count=explorers),
        Inspectors=SimpleNamespace(Count=inspectors),
        Quit=lambda: calls.append("quit"),
    )
    session = OutlookSession(app, object(), started)
    session.close()
    assert calls == ["quit"] * quits + ["uninitialize"]
    assert session.app is None and session.namespace is None
