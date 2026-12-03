"""Regression tests for environment switching lifecycle and scrollbar/refresh throttling."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import wx

from tfx_quant.application.settings.trading_settings import Environment
from tfx_quant.desktop.app import TfxQuantApp
from tfx_quant.desktop.composition import load_settings
from tfx_quant.desktop.readiness_frame import ReadinessFrame
from tfx_quant.desktop.trading_activity_panel import TradingActivityPanel


def test_readiness_frame_shutdown_is_idempotent() -> None:
    unsubscribe = MagicMock()
    child = SimpleNamespace(close=MagicMock())
    frame = SimpleNamespace(
        _closing=False,
        _contract_rollover_timer=SimpleNamespace(Stop=MagicMock()),
        _night_resume_timer=SimpleNamespace(Stop=MagicMock()),
        _quote_watchdog_timer=SimpleNamespace(Stop=MagicMock()),
        _market=child,
        _activity=SimpleNamespace(close=MagicMock()),
        _reconciliation=SimpleNamespace(close=MagicMock()),
        _emergency_flatten=SimpleNamespace(close=MagicMock()),
        _unsubscribers=[unsubscribe],
    )

    ReadinessFrame.shutdown(frame)  # type: ignore[arg-type]
    ReadinessFrame.shutdown(frame)  # type: ignore[arg-type]

    assert frame._closing is True
    frame._contract_rollover_timer.Stop.assert_called_once()
    frame._night_resume_timer.Stop.assert_called_once()
    frame._quote_watchdog_timer.Stop.assert_called_once()
    child.close.assert_called_once()
    unsubscribe.assert_called_once()
    assert frame._unsubscribers == []


def test_trading_activity_resize_skips_redundant_fit_inside() -> None:
    parent = MagicMock(spec=wx.ScrolledWindow)
    grid = MagicMock(spec=wx.ListCtrl)
    grid.GetItemCount.return_value = 0
    grid.GetCharHeight.return_value = 14
    grid.GetSize.return_value = wx.Size(400, 200)
    grid.GetClientSize.return_value = wx.Size(396, 196)

    notebook = MagicMock()
    notebook.GetCurrentPage.return_value = grid
    notebook.GetSize.return_value = wx.Size(400, 64)

    panel = SimpleNamespace(
        _expanded=True,
        _last_notebook_height=None,
        _notebook=notebook,
        FromDIP=lambda v: v,
        Layout=MagicMock(),
        GetParent=lambda: parent,
    )

    TradingActivityPanel._resize_history(panel)  # type: ignore[arg-type]
    assert parent.FitInside.call_count == 1
    assert panel.Layout.call_count == 1

    # Second call with identical geometry must not trigger Layout() or FitInside().
    TradingActivityPanel._resize_history(panel)  # type: ignore[arg-type]
    assert parent.FitInside.call_count == 1
    assert panel.Layout.call_count == 1


def test_trading_activity_coalesces_burst_events(monkeypatch: pytest.MonkeyPatch) -> None:
    scheduled: list[object] = []
    monkeypatch.setattr(wx, "CallAfter", lambda fn, *a, **kw: scheduled.append(fn))

    panel = SimpleNamespace(
        _closing=False,
        _refresh_pending=False,
        refresh=MagicMock(),
        _run_coalesced_refresh=lambda: None,
    )

    TradingActivityPanel._on_event(panel, object())  # type: ignore[arg-type]
    TradingActivityPanel._on_event(panel, object())  # type: ignore[arg-type]
    TradingActivityPanel._on_event(panel, object())  # type: ignore[arg-type]

    assert len(scheduled) == 1
    assert panel._refresh_pending is True


def test_switch_environment_recovers_when_build_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    wx.GetApp() or wx.App()
    settings = load_settings(Path("src/tfx_quant/desktop/settings.example.json"))
    app = TfxQuantApp(settings)
    try:
        import tfx_quant.desktop.__main__ as desktop_main

        original_build = desktop_main.build_and_start_services
        shown_errors: list[str] = []

        def fake_message_box(msg: str, *_a: object, **_kw: object) -> int:
            shown_errors.append(msg)
            return wx.OK

        monkeypatch.setattr(wx, "MessageBox", fake_message_box)

        def fail_on_prod(s: object) -> object:
            if getattr(s, "environment", None) is Environment.PRODUCTION:
                raise RuntimeError("mock preflight failure")
            return original_build(s)  # type: ignore[arg-type]

        monkeypatch.setattr(desktop_main, "build_and_start_services", fail_on_prod)

        app.switch_environment(Environment.PRODUCTION)

        assert shown_errors == ["mock preflight failure"]
        assert app._settings.environment is Environment.TEST
        assert app._services is not None
        assert app._frame is not None
    finally:
        if app._frame is not None:
            app._frame.shutdown()
            app._frame.Destroy()
        if app._services is not None:
            from tfx_quant.desktop.__main__ import stop_services

            stop_services(app._services)
