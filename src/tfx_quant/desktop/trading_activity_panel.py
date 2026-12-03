"""委託／成交・持倉・損益・交易報告 — one panel, four tabs, shared by 正式環境 and 測試環境.

Every tab is thin glue over a wx-free view-model (`desktop.view_models`); the panel only
maps rows to `wx.ListCtrl` lines and refreshes on a timer plus the relevant events. In
UAT every row is simulated, so the P&L / positions / report tabs also carry the
`simulation=true` marking their view-models already set.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import wx

from tfx_quant.application.events.events import (
    LatestPriceObserved,
    OrderStateTransitioned,
    TradeLedgerFillRecorded,
)
from tfx_quant.desktop.composition import ServiceContainer
from tfx_quant.desktop.view_models.historical_trades_view_model import missed_trades
from tfx_quant.desktop.view_models.orders_view_model import build_orders_view
from tfx_quant.desktop.view_models.pnl_view_model import build_pnl_view
from tfx_quant.desktop.view_models.positions_view_model import build_positions_view
from tfx_quant.desktop.view_models.trade_report_view_model import (
    build_trade_report_view,
    executed_trade_details,
)
from tfx_quant.domain.signal import SignalKind
from tfx_quant.domain.timestamp import TAIPEI_TZ

_ATTENTION_BG = wx.Colour(120, 30, 30)
_SIM_BG = wx.Colour(60, 45, 12)
_MAX_VISIBLE_TRADES = 10


def _money(value: Decimal | None) -> str:
    return "—" if value is None else f"{value:,.0f}"


class TradingActivityPanel(wx.Panel):
    def __init__(self, parent: wx.Window, services: ServiceContainer) -> None:
        super().__init__(parent)
        self._services = services
        notebook = wx.Notebook(self)
        self._notebook = notebook
        self._orders = _grid(
            notebook,
            [
                "本機單號",
                "券商單號",
                "商品／契約",
                "方向",
                "開平",
                "口數",
                "已成交",
                "委託價",
                "成交均價",
                "效期",
                "狀態",
                "訊號時間",
                "送單時間",
                "更新時間",
                "交易原因",
                "狀態細節",
            ],
        )
        self._positions = _grid(
            notebook, ["商品", "契約", "淨口數", "均價", "現價", "未實現", "資料品質", "更新時間"]
        )
        self._pnl = _grid(
            notebook, ["期間", "毛損益", "手續費", "交易稅", "淨損益", "口數", "暫定", "模擬"]
        )
        self._report = _grid(
            notebook,
            [
                "進場訊號時間",
                "進場時間",
                "出場訊號時間",
                "出場時間",
                "商品／契約",
                "方向",
                "口數",
                "開倉價",
                "平倉價",
                "毛損益",
                "手續費",
                "交易稅",
                "淨損益",
                "成交性質",
                "進場原因",
                "出場原因",
                "進場委託／成交號",
                "出場委託／成交號",
            ],
        )
        notebook.AddPage(self._orders, "委託／成交")
        notebook.AddPage(self._positions, "持倉")
        notebook.AddPage(self._pnl, "損益")
        notebook.AddPage(self._report, "交易歷史", select=True)

        self._summary = wx.StaticText(self, label="")
        self._expanded = True
        self._closing = False
        self._refresh_pending = False
        self._last_notebook_height: int | None = None
        self._last_summary: str | None = None
        self._grid_snapshots: dict[int, list[tuple[tuple[str, ...], bool, bool]]] = {}
        self._toggle = wx.Button(self, label="▼ 收合交易區")
        self._toggle.Bind(wx.EVT_BUTTON, lambda _event: self._set_expanded(not self._expanded))
        outer = wx.BoxSizer(wx.VERTICAL)
        outer.Add(self._toggle, 0, wx.BOTTOM, 6)
        outer.Add(self._summary, 0, wx.ALL, 6)
        outer.Add(notebook, 0, wx.EXPAND)
        self.SetSizer(outer)
        notebook.Bind(wx.EVT_NOTEBOOK_PAGE_CHANGED, self._on_page_changed)

        self._timer = wx.Timer(self)
        self.Bind(wx.EVT_TIMER, self._on_timer, self._timer)
        self.Bind(wx.EVT_WINDOW_DESTROY, self._on_destroy)
        self._unsubscribers = [
            services.event_coordinator.subscribe(OrderStateTransitioned, self._on_event),
            services.event_coordinator.subscribe(TradeLedgerFillRecorded, self._on_event),
            services.event_coordinator.subscribe(LatestPriceObserved, self._on_event),
        ]
        self._timer.Start(2000)
        self.refresh()

    def _on_timer(self, _event: wx.TimerEvent) -> None:
        if self._closing:
            return
        self.refresh()

    def _on_event(self, _event: object) -> None:
        if self._closing or self._refresh_pending:
            return
        self._refresh_pending = True
        wx.CallAfter(self._run_coalesced_refresh)

    def _run_coalesced_refresh(self) -> None:
        self._refresh_pending = False
        if self._closing:
            return
        self.refresh()

    def show_history(self) -> None:
        """Reveal executed and hypothetical trades from the dashboard shortcut."""
        self._set_expanded(True)
        self._notebook.SetSelection(3)
        self.refresh()
        self._report.SetFocus()

    def _set_expanded(self, expanded: bool) -> None:
        self._expanded = expanded
        self._summary.Show(expanded)
        self._notebook.Show(expanded)
        self._toggle.SetLabel("▼ 收合交易區" if expanded else "▶ 展開交易區")
        self._last_notebook_height = None
        self._resize_history()

    def _on_page_changed(self, event: wx.BookCtrlEvent) -> None:
        self._last_notebook_height = None
        self._resize_history()
        event.Skip()

    def _resize_history(self) -> None:
        if not self._expanded:
            if self._last_notebook_height != 0:
                self._last_notebook_height = 0
                self.Layout()
                parent = self.GetParent()
                parent.Layout()
                if isinstance(parent, wx.ScrolledWindow):
                    parent.FitInside()
            return
        grid = self._notebook.GetCurrentPage()
        if isinstance(grid, wx.ListCtrl):
            count = grid.GetItemCount()
            if count:
                rect = grid.GetItemRect(0)
                row_height = rect.height
                # The first item may be above the viewport when scrolled.
                header_height = rect.y + grid.GetTopItem() * row_height
            else:
                row_height = grid.GetCharHeight() + self.FromDIP(6)
                header_height = row_height + self.FromDIP(4)
            target_height = header_height + max(1, min(count, _MAX_VISIBLE_TRADES)) * row_height
            # Reserve native borders and the horizontal scrollbar, if present.
            target_height += max(0, grid.GetSize().height - grid.GetClientSize().height)
            if target_height == self._last_notebook_height:
                return
            self._notebook.SetMinSize((-1, -1))
            self._notebook.SetMaxSize((-1, -1))
            self._notebook.SetPageSize(wx.Size(max(1, grid.GetSize().width), target_height))
            height = self._notebook.GetSize().height
            self._notebook.SetMinSize((-1, height))
            self._notebook.SetMaxSize((-1, height))
            self._last_notebook_height = target_height
        self.Layout()
        parent = self.GetParent()
        parent.Layout()
        if isinstance(parent, wx.ScrolledWindow):
            parent.FitInside()

    def close(self) -> None:
        if self._closing:
            return
        self._closing = True
        self._timer.Stop()
        for unsubscribe in self._unsubscribers:
            unsubscribe()
        self._unsubscribers.clear()

    def _on_destroy(self, event: wx.WindowDestroyEvent) -> None:
        if event.GetEventObject() is self:
            self.close()
        event.Skip()

    def refresh(self) -> None:
        if self._closing:
            return
        services = self._services
        end = services.clock.now().value.astimezone(TAIPEI_TZ).date()
        start = end - timedelta(days=62)

        orders = build_orders_view(services.order_repository)
        self._update_grid(
            self._orders,
            [
                (
                    [
                        r.local_order_id[:8],
                        r.broker_order_no or "—",
                        r.instrument_contract,
                        r.direction,
                        r.effect,
                        str(r.lots),
                        str(r.cumulative_filled),
                        r.requested_price,
                        r.average_fill_price,
                        r.time_in_force,
                        r.status,
                        r.triggered_at,
                        r.created_at,
                        r.updated_at,
                        r.reason,
                        r.status_detail,
                    ],
                    r.needs_attention,
                    False,
                )
                for r in orders
            ],
        )

        positions = build_positions_view(services.position_valuation_service)
        self._update_grid(
            self._positions,
            [
                (
                    [
                        p.instrument,
                        p.contract,
                        str(p.net_lots),
                        f"{p.avg_cost:,.2f}",
                        "—" if p.mark_price is None else f"{p.mark_price:,.2f}",
                        _money(p.unrealized_pnl),
                        p.price_quality,
                        p.last_price_at or "—",
                    ],
                    p.unrealized_pnl is None,
                    positions.simulation,
                )
                for p in positions.rows
            ],
        )

        pnl = build_pnl_view(services.trade_report_facade, start, end)
        self._update_grid(
            self._pnl,
            [
                (
                    [
                        r.period,
                        _money(r.gross_pnl),
                        _money(r.commission),
                        _money(r.tax),
                        _money(r.net_pnl),
                        str(r.filled_lots),
                        "是" if r.provisional else "",
                        "是" if r.simulation else "",
                    ],
                    r.provisional,
                    r.simulation,
                )
                for r in pnl.daily
            ],
        )

        orders_for_history = list(services.order_repository.list_all())
        candidates = list(services.quote_runtime.historical_trades())
        report = build_trade_report_view(services.trade_report_facade, start, end).report
        details = executed_trade_details(report, orders_for_history, candidates)
        self._update_grid(
            self._report,
            [
                (
                    [
                        details[t].entry_signal_at,
                        details[t].entry_at,
                        details[t].exit_signal_at,
                        details[t].exit_at,
                        f"{t.instrument.value} / {t.contract.code}",
                        "做多" if t.side.value == "BUY" else "做空",
                        str(t.quantity),
                        f"{t.open_price:,.2f}",
                        f"{t.close_price:,.2f}",
                        _money(t.gross_pnl),
                        _money(t.commission),
                        _money(t.tax),
                        _money(t.net_pnl),
                        "模擬成交" if t.simulation else "實際成交",
                        details[t].entry_reason,
                        details[t].exit_reason,
                        details[t].entry_reference,
                        details[t].exit_reference,
                    ],
                    t.provisional,
                    t.simulation,
                )
                for t in report.realized_trades
            ]
            + [
                (
                    [
                        (
                            candidate.decision.at.value.strftime("%Y-%m-%d %H:%M:%S")
                            if candidate.decision.signal_kind is not SignalKind.EXIT_ALL
                            else "—"
                        ),
                        "—",
                        (
                            candidate.decision.at.value.strftime("%Y-%m-%d %H:%M:%S")
                            if candidate.decision.signal_kind is SignalKind.EXIT_ALL
                            else "—"
                        ),
                        "—",
                        f"{candidate.record.bar.instrument.value} / "
                        f"{candidate.record.bar.contract.code}",
                        "買進" if candidate.side.value == "BUY" else "賣出",
                        str(candidate.quantity),
                        str(candidate.decision.current_price),
                        "—",
                        "—",
                        "—",
                        "—",
                        "—",
                        ("歷史模擬・成交處理中" if services.simulation else "歷史推算・未實際成交"),
                        (
                            candidate.decision.reason
                            if candidate.decision.signal_kind is not SignalKind.EXIT_ALL
                            else "—"
                        ),
                        (
                            candidate.decision.reason
                            if candidate.decision.signal_kind is SignalKind.EXIT_ALL
                            else "—"
                        ),
                        "—",
                        "—",
                    ],
                    False,
                    True,
                )
                for candidate in missed_trades(
                    candidates,
                    orders_for_history,
                    services.broker_session.selected_account,
                )
            ],
        )

        marker = "　[模擬]" if positions.simulation else ""
        total = "—" if positions.total_pnl is None else f"{positions.total_pnl:,.0f}"
        summary_text = (
            f"已實現 {positions.realized_pnl:,.0f}　未實現 {_money(positions.unrealized_pnl)}　"
            f"總計 {total}{marker}　"
            + (
                "歷史模擬：訊號依序成交並計入模擬庫存／損益"
                if services.simulation
                else "歷史推算：目前商品／契約，假設訊號價成交，不計入損益"
            )
        )
        if summary_text != self._last_summary:
            self._last_summary = summary_text
            self._summary.SetLabel(summary_text)
        self._resize_history()

    def _update_grid(
        self, grid: wx.ListCtrl, rows: list[tuple[list[str], bool, bool]]
    ) -> None:
        snapshot = [(tuple(cells), attention, simulated) for cells, attention, simulated in rows]
        grid_id = id(grid)
        if self._grid_snapshots.get(grid_id) == snapshot:
            return
        self._grid_snapshots[grid_id] = snapshot
        grid.Freeze()
        try:
            _fill_grid(grid, rows)
        finally:
            grid.Thaw()


def _grid(parent: wx.Window, columns: list[str]) -> wx.ListCtrl:
    grid = wx.ListCtrl(parent, style=wx.LC_REPORT | wx.LC_SINGLE_SEL)
    for index, name in enumerate(columns):
        grid.InsertColumn(index, name, width=wx.LIST_AUTOSIZE_USEHEADER)
    return grid


def _fill_grid(grid: wx.ListCtrl, rows: list[tuple[list[str], bool, bool]]) -> None:
    # Update in place so the periodic refresh does not reset the user's scroll.
    while grid.GetItemCount() > len(rows):
        grid.DeleteItem(grid.GetItemCount() - 1)
    for row, (cells, attention, simulated) in enumerate(rows):
        if row >= grid.GetItemCount():
            grid.InsertItem(row, cells[0])
        else:
            grid.SetItem(row, 0, cells[0])
        for column, value in enumerate(cells[1:], start=1):
            grid.SetItem(row, column, value)
        if attention:
            grid.SetItemBackgroundColour(row, _ATTENTION_BG)
        elif simulated:
            grid.SetItemBackgroundColour(row, _SIM_BG)
        else:
            grid.SetItemBackgroundColour(row, grid.GetBackgroundColour())


__all__ = ["TradingActivityPanel"]
