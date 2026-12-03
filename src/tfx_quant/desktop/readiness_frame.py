"""Main desktop dashboard: market data first, broker login optional."""

from __future__ import annotations

from datetime import datetime, timedelta
from math import ceil

import wx

from tfx_quant.application.events.events import (
    BarClosed,
    BrokerLoggedOut,
    BrokerLoginSucceeded,
    BrokerSessionReady,
    InstrumentSwitchCompleted,
    MarketDataFreshnessChanged,
)
from tfx_quant.application.market_data.quote_session import next_night_session_open
from tfx_quant.application.ports.quote_gateway import QuoteConnectionState
from tfx_quant.application.settings.trading_settings import Environment
from tfx_quant.desktop.composition import ServiceContainer, start_test_env_quote_login
from tfx_quant.desktop.emergency_flatten_panel import EmergencyFlattenPanel
from tfx_quant.desktop.instrument_selection_panel import InstrumentSelectionPanel
from tfx_quant.desktop.log_viewer import LogViewerFrame
from tfx_quant.desktop.login_dialog import LoginDialog
from tfx_quant.desktop.market_data_panel import MarketDataPanel
from tfx_quant.desktop.reconciliation_panel import ReconciliationPanel
from tfx_quant.desktop.simulation_banner import SimulationBanner
from tfx_quant.desktop.trading_activity_panel import TradingActivityPanel
from tfx_quant.domain.timestamp import TAIPEI_TZ
from tfx_quant.infrastructure.yuanta import login_preferences
from tfx_quant.telemetry import get_logger, log_info, log_warning

_logger = get_logger(__name__)

_BG = wx.Colour(15, 23, 42)
_TEXT = wx.Colour(203, 213, 225)

# Begin login and subscription ten seconds before the night session opens.
_NIGHT_RESUME_LEAD = timedelta(seconds=10)

# wx.Timer takes a signed 32-bit millisecond interval. Long waits are split without
# resolving contracts until the actual expiry deadline is reached.
_MAX_TIMER_DELAY_MS = 2_147_483_647
_QUOTE_WATCHDOG_INTERVAL_MS = 3_000

_ENVIRONMENT_CHOICES: tuple[Environment, ...] = (Environment.TEST, Environment.PRODUCTION)
_ENVIRONMENT_LABELS = ("模擬下單（真實行情）", "正式下單（PRODUCTION）")
_PRODUCTION_SWITCH_CONFIRM = (
    "即將切換到「正式下單」執行環境。之後的委託將經由元大 API 送出到正式主機，\n"
    "可能影響真實帳戶與交易資料。確定要切換嗎？"
)


class ReadinessFrame(wx.Frame):
    def __init__(self, parent: wx.Window | None, services: ServiceContainer) -> None:
        title = "TfxQuant — 測試環境（真實行情・模擬下單）" if services.simulation else "TfxQuant"
        super().__init__(parent, title=title, size=(1180, 760))
        self._services = services
        self._closing = False
        panel = wx.ScrolledWindow(self, style=wx.VSCROLL | wx.HSCROLL)
        panel.SetScrollRate(10, 10)
        self._dashboard = panel
        panel.SetBackgroundColour(_BG)
        root = wx.BoxSizer(wx.VERTICAL)

        if services.simulation:
            root.Add(SimulationBanner(panel, services), 0, wx.EXPAND)

        top = wx.BoxSizer(wx.HORIZONTAL)
        brand_label = (
            "TfxQuant  [測試環境 — 真實行情・模擬下單]" if services.simulation else "TfxQuant"
        )
        brand = wx.StaticText(panel, label=brand_label)
        brand.SetForegroundColour(wx.WHITE)
        brand.SetFont(brand.GetFont().Bold().Scale(1.6))
        top.Add(brand, 0, wx.ALIGN_CENTER_VERTICAL)
        top.AddSpacer(16)
        self._environment_radio = wx.RadioBox(
            panel, label="執行環境", choices=list(_ENVIRONMENT_LABELS), style=wx.RA_SPECIFY_COLS
        )
        self._environment_radio.SetSelection(
            _ENVIRONMENT_CHOICES.index(services.settings.environment)
        )
        self._environment_radio.Bind(wx.EVT_RADIOBOX, self._on_environment_changed)
        for child in self._environment_radio.GetChildren():
            child.SetForegroundColour(_TEXT)
        self._environment_radio.SetForegroundColour(_TEXT)
        top.Add(self._environment_radio, 0, wx.ALIGN_CENTER_VERTICAL)
        top.AddStretchSpacer()
        self._login_state = wx.StaticText(panel, label="交易與行情未登入")
        self._login_state.SetForegroundColour(_TEXT)
        top.Add(self._login_state, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 12)
        history_button = wx.Button(panel, label="交易歷史")
        history_button.Bind(wx.EVT_BUTTON, self._on_show_trade_history)
        top.Add(history_button, 0, wx.RIGHT, 8)
        self._log_button = wx.Button(panel, label="查看所有日誌")
        self._log_button.Bind(wx.EVT_BUTTON, self._on_show_logs)
        top.Add(self._log_button, 0, wx.RIGHT, 8)
        self._login_button = wx.Button(panel, label="行情登入" if services.simulation else "登入")
        self._login_button.Bind(wx.EVT_BUTTON, self._on_login)
        top.Add(self._login_button, 0)
        root.Add(top, 0, wx.EXPAND | wx.ALL, 20)

        self._selector = InstrumentSelectionPanel(panel, services)
        self._selector.SetBackgroundColour(_BG)
        for child in self._selector.GetChildren():
            if isinstance(child, wx.StaticText):
                child.SetForegroundColour(_TEXT)
        root.Add(self._selector, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 20)

        self._market = MarketDataPanel(panel, services)
        root.Add(self._market, 1, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 20)

        self._activity = TradingActivityPanel(panel, services)
        self._activity.SetBackgroundColour(_BG)
        for child in self._activity.GetChildren():
            if isinstance(child, wx.StaticText):
                child.SetForegroundColour(_TEXT)
        root.Add(self._activity, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 20)

        self._reconciliation = ReconciliationPanel(panel, services)
        self._reconciliation.SetBackgroundColour(_BG)
        for child in self._reconciliation.GetChildren():
            if isinstance(child, wx.StaticText):
                child.SetForegroundColour(_TEXT)
        root.Add(self._reconciliation, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 20)

        self._emergency_flatten = EmergencyFlattenPanel(panel, services)
        self._emergency_flatten.SetBackgroundColour(_BG)
        for child in self._emergency_flatten.GetChildren():
            if isinstance(child, wx.StaticText):
                child.SetForegroundColour(_TEXT)
        root.Add(self._emergency_flatten, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 20)

        panel.SetSizer(root)
        panel.FitInside()

        self._unsubscribers = [
            services.event_coordinator.subscribe(BrokerLoginSucceeded, self._on_login_succeeded),
            services.event_coordinator.subscribe(BrokerSessionReady, self._on_session_ready),
            services.event_coordinator.subscribe(BrokerLoggedOut, self._on_event),
            services.event_coordinator.subscribe(
                InstrumentSwitchCompleted, self._on_contract_changed
            ),
            services.event_coordinator.subscribe(BarClosed, self._on_event),
            services.event_coordinator.subscribe(MarketDataFreshnessChanged, self._on_event),
        ]
        self.Bind(wx.EVT_CLOSE, self._on_close)

        # Independent night-session resume: the market-data panel's 5s timer already
        # reconnects the feed, but this scheduled one-shot guarantees recording picks
        # back up the moment the T+1 session opens at 15:00:00 even if that panel is
        # not driving refreshes, and it survives for the whole life of the window.
        self._pending_night_open = datetime.now(TAIPEI_TZ)
        self._night_resume_timer = wx.Timer(self)
        self.Bind(wx.EVT_TIMER, self._on_night_resume_wake, self._night_resume_timer)
        self.Bind(wx.EVT_WINDOW_DESTROY, self._on_destroy)
        self._arm_night_resume()

        # Backup path independent of MarketDataPanel's repaint timer. It continuously
        # drives quote health checks, reconnects and subscription retries even when the
        # market panel is hidden or its own refresh handler stops running.
        self._quote_watchdog_timer = wx.Timer(self)
        self.Bind(wx.EVT_TIMER, self._on_quote_watchdog_wake, self._quote_watchdog_timer)
        self._quote_watchdog_timer.Start(_QUOTE_WATCHDOG_INTERVAL_MS)

        self._contract_rollover_timer = wx.Timer(self)
        self.Bind(wx.EVT_TIMER, self._on_contract_rollover_wake, self._contract_rollover_timer)
        self._arm_contract_rollover()

        self.Centre()
        self._refresh()

    def _arm_contract_rollover(self) -> None:
        self._contract_rollover_timer.Stop()
        if self._closing:
            return
        selection = self._services.instrument_selection
        current = selection.current
        if current is None:
            return
        delay = (current.entry.expires_at - self._services.clock.now().value).total_seconds()
        if delay <= 0 and selection.auto_refresh_error:
            # Missing master data/blocked switch is visible in the UI. Do not spin
            # on an already-expired deadline; an explicit switch re-arms the timer.
            return
        self._contract_rollover_timer.StartOnce(
            min(_MAX_TIMER_DELAY_MS, max(1, ceil(delay * 1000)))
        )

    def _on_contract_rollover_wake(self, _event: wx.TimerEvent) -> None:
        if self._closing:
            return
        selection = self._services.instrument_selection
        current = selection.current
        if current is None:
            return
        if self._services.clock.now().value < current.entry.expires_at:
            self._arm_contract_rollover()
            return
        try:
            if not selection.refresh_auto_selection():
                self._selector.refresh()  # Show a blocked rollover or missing master.
        except Exception as exc:  # noqa: BLE001
            log_warning(_logger, "contract_rollover_failed", error=str(exc))
            return
        self._arm_contract_rollover()

    def _on_contract_changed(self, _event: InstrumentSwitchCompleted) -> None:
        wx.CallAfter(self._apply_contract_change)

    def _apply_contract_change(self) -> None:
        if self._closing:
            return
        self._arm_contract_rollover()
        self._refresh()

    # -- night-session resume schedule ---------------------------------------------------

    def _arm_night_resume(self) -> None:
        now = datetime.now(TAIPEI_TZ)
        open_at = next_night_session_open(now)
        wake_at = open_at - _NIGHT_RESUME_LEAD
        if wake_at <= now:
            open_at = next_night_session_open(open_at)
            wake_at = open_at - _NIGHT_RESUME_LEAD
        self._pending_night_open = open_at
        self._night_resume_timer.StartOnce(max(1, round((wake_at - now).total_seconds() * 1000)))

    def _on_night_resume_wake(self, _event: wx.TimerEvent) -> None:
        if getattr(self, "_closing", False):
            return
        # Connect at 14:59:50 rather than delaying login until the first trade.
        try:
            self._resume_market_data()
        finally:
            if not getattr(self, "_closing", False):
                self._arm_night_resume()

    def _resume_market_data(self) -> None:
        try:
            self._services.quote_runtime.refresh()
            log_info(_logger, "market_data_night_session_resume_triggered")
        except Exception as exc:  # noqa: BLE001
            log_warning(
                _logger,
                "market_data_night_session_resume_failed",
                error=str(exc),
                error_type=type(exc).__name__,
            )

    def _on_quote_watchdog_wake(self, _event: wx.TimerEvent) -> None:
        if self._closing:
            return
        try:
            self._services.quote_runtime.refresh()
        except Exception as exc:  # noqa: BLE001
            log_warning(
                _logger,
                "market_data_backup_watchdog_failed",
                error=str(exc),
                error_type=type(exc).__name__,
            )

    def _on_destroy(self, event: wx.WindowDestroyEvent) -> None:
        if event.GetEventObject() is self:
            self.shutdown()
        event.Skip()

    def _on_show_trade_history(self, _event: wx.CommandEvent) -> None:
        self._activity.show_history()
        self._dashboard.FitInside()
        position = self._dashboard.CalcUnscrolledPosition(self._activity.GetPosition())
        _, step_y = self._dashboard.GetScrollPixelsPerUnit()
        self._dashboard.Scroll(0, max(0, position.y // max(1, step_y)))

    def _on_show_logs(self, _event: wx.CommandEvent) -> None:
        LogViewerFrame(self).Show()

    # -- environment selector --------------------------------------------------------

    def _on_environment_changed(self, _event: wx.CommandEvent) -> None:
        chosen = _ENVIRONMENT_CHOICES[self._environment_radio.GetSelection()]
        if chosen is self._services.settings.environment:
            return
        app = wx.GetApp()
        blocked = app.can_switch_environment()
        if blocked is not None:
            wx.MessageBox(blocked, "無法切換執行環境", wx.OK | wx.ICON_WARNING, self)
            self.sync_environment_selector(self._services.settings.environment)
            return
        if chosen is Environment.PRODUCTION:
            confirmed = (
                wx.MessageBox(
                    _PRODUCTION_SWITCH_CONFIRM, "切換到正式環境", wx.YES_NO | wx.ICON_WARNING, self
                )
                == wx.YES
            )
            if not confirmed:
                self.sync_environment_selector(self._services.settings.environment)
                return
        app.switch_environment(chosen)

    def sync_environment_selector(self, environment: Environment) -> None:
        self._environment_radio.SetSelection(_ENVIRONMENT_CHOICES.index(environment))

    def open_login_dialog(self) -> None:
        """Public — `TfxQuantApp` calls this on the freshly rebuilt frame after an
        environment switch so the operator's login flow continues without a second click."""
        self._on_login(wx.CommandEvent())

    def _on_login(self, _event: wx.CommandEvent) -> None:
        if self._services.simulation:
            self._prompt_for_test_env_quote_login()
            return
        if self._services.broker_session.capabilities.is_session_ready:
            self._services.broker_session.stop()
            self._services.quote_runtime.stop()
            return
        dialog = LoginDialog(self, self._services)
        try:
            dialog.ShowModal()
        finally:
            dialog.Destroy()

    def _prompt_for_test_env_quote_login(self) -> None:
        from tfx_quant.desktop.quote_login_dialog import QuoteLoginDialog

        remembered = login_preferences.load().remembered_user_id
        dialog = QuoteLoginDialog(self, remembered_user_id=remembered)
        try:
            if dialog.ShowModal() != wx.ID_OK or dialog.credentials is None:
                return
            user_id, password = dialog.credentials
        finally:
            dialog.Destroy()
        login_preferences.save_remembered_user_id(user_id)
        try:
            start_test_env_quote_login(self._services, user_id, password)
        except Exception as exc:
            wx.MessageBox(str(exc), "行情登入失敗", wx.OK | wx.ICON_ERROR, self)
        self._refresh()

    def _on_login_succeeded(self, event: BrokerLoginSucceeded) -> None:
        # Deliberately no account switcher: use the remembered account when present,
        # otherwise deterministically select the first account returned by Yuanta.
        if self._services.broker_session.selected_account is None and event.accounts:
            self._services.broker_session.select_account(event.accounts[0])
        wx.CallAfter(self._refresh)

    def _on_session_ready(self, event: BrokerSessionReady) -> None:
        login_preferences.save_remembered_account_no(event.account.account_no)
        wx.CallAfter(self._refresh)

    def _on_event(self, _event: object) -> None:
        wx.CallAfter(self._refresh)

    def _refresh(self) -> None:
        if self._closing or not self:
            return
        if self._services.simulation:
            quote_ready = self._services.quote_runtime.state is QuoteConnectionState.LOGGED_ON
            self._login_state.SetLabel(
                "交易：本機模擬　·　行情：元大即時（真實）"
                f"{'　已登入' if quote_ready else '　未登入'}"
            )
            self._login_button.SetLabel("行情登入")
            self._selector.refresh()
            self._market.refresh()
            return
        # The two logins are independent (see composition.readiness_rows): the trading
        # OCX and the quote OCX authenticate separately, so this label must not report
        # 行情 from the broker session alone.
        trading_ready = self._services.broker_session.capabilities.is_session_ready
        quote_ready = self._services.quote_runtime.state is QuoteConnectionState.LOGGED_ON
        self._login_state.SetLabel(
            f"交易{'已' if trading_ready else '未'}登入 · 行情{'已' if quote_ready else '未'}登入"
        )
        self._login_button.SetLabel("登出" if trading_ready else "登入")
        self._selector.refresh()
        self._market.refresh()

    def shutdown(self) -> None:
        """Stop all timers and unsubscribe event handlers before destroying the frame.

        Stopping child timers and unsubscribing synchronously before `Destroy()` prevents
        pending timer ticks or queued `wx.CallAfter` callbacks from touching widgets
        mid-teardown (which can trigger native heap corruption on Windows).
        """
        if self._closing:
            return
        self._closing = True
        self._contract_rollover_timer.Stop()
        self._night_resume_timer.Stop()
        self._quote_watchdog_timer.Stop()
        for child in (
            getattr(self, "_market", None),
            getattr(self, "_activity", None),
            getattr(self, "_reconciliation", None),
            getattr(self, "_emergency_flatten", None),
        ):
            close = getattr(child, "close", None)
            if callable(close):
                close()
        for unsubscribe in self._unsubscribers:
            unsubscribe()
        self._unsubscribers.clear()

    def _on_close(self, event: wx.CloseEvent) -> None:
        ReadinessFrame.shutdown(self)
        event.Skip()
