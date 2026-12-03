"""Watchlist table driven by read-only worker snapshots."""

from PySide6.QtCore import QSignalBlocker, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QFrame, QHBoxLayout, QHeaderView, QTableWidgetItem, QVBoxLayout

from .gui_state import DesktopSnapshot, supported_minutes
from .gui_widgets import button, label, local_time, table
from .market_data import PriceStatus
from .watchlist import WATCH_TIMEFRAME, WatchItem

STATUS_TEXT = {
    PriceStatus.WARMING_UP: "Warming up",
    PriceStatus.READY: "Polling",
    PriceStatus.STALE: "Stale",
}


class WatchlistPanel(QFrame):
    selection_changed = Signal()

    def __init__(self):
        super().__init__()
        self.setObjectName("card")
        self._items: tuple[WatchItem, ...] = ()
        self._signature = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(8)
        header = QHBoxLayout()
        header.addWidget(label("Watchlist", "cardTitle"))
        header.addStretch()
        self.browse_button = button("Browse markets")
        self.remove_button = button("Remove selected")
        header.addWidget(self.browse_button)
        header.addWidget(self.remove_button)
        layout.addLayout(header)
        self.empty = label("Add a symbol from Markets to follow its price here.", "muted")
        layout.addWidget(self.empty)
        price_heading = f"PRICE · {WATCH_TIMEFRAME // 60}m"
        self.table = table(
            ["SYMBOL", "PRODUCT", price_heading, "UPDATED", "MARKET", "PAYOUT", "EXPIRY", "MODE", "FEED"]
        )
        self.table.setAccessibleName("Watched markets and feed status")
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.table.verticalHeader().setDefaultSectionSize(26)
        self.table.itemSelectionChanged.connect(self._show_feed_reason)
        self.table.itemSelectionChanged.connect(self.selection_changed)
        self.table.hide()
        layout.addWidget(self.table)
        self.feed_reason = label("", "muted", wrap=True)
        self.feed_reason.hide()
        layout.addWidget(self.feed_reason)

    def selected(self) -> WatchItem | None:
        rows = self.table.selectionModel().selectedRows()
        return self._items[rows[0].row()] if rows else None

    def render(self, snapshot: DesktopSnapshot) -> None:
        now = snapshot.now()
        instruments = {(s.active_id, s.product): s for s in snapshot.symbols}
        display_rows = []
        for row in snapshot.watchlist:
            item, price = row.item, row.price
            instrument = instruments.get(item.key)
            last = price.series.candles[-1] if price.series and price.series.candles else None
            minutes = supported_minutes(instrument) if instrument else ()
            payout = (
                instrument.payout_percent if instrument and not snapshot.catalog_stale else None
            )
            market_status = (
                instrument.market_status(None if snapshot.catalog_stale else now).title()
                if instrument
                else "Unavailable"
            )
            status = STATUS_TEXT[price.status] if instrument else "Unavailable"
            reason = (
                price.reason if instrument else "This product is absent from the account catalog."
            )
            if instrument and price.streaming:
                status = "Streaming"
                reason = "Receiving live candle updates over WebSocket."
            values = (
                item.symbol,
                item.product.title(),
                format(last.close, "f") if last else "—",
                local_time(price.received_at) if price.received_at is not None else "—",
                market_status,
                f"{payout}%" if payout is not None else "—",
                ", ".join(f"{value}m" for value in minutes) or "—",
                "Observe" if row.observing else "—",
                status,
            )
            display_rows.append((item, values, reason))
        if display_rows == self._signature:
            return
        self._signature = display_rows
        selected = self.selected()
        items = tuple(row.item for row in snapshot.watchlist)
        items_changed = items != self._items
        self._items = items
        selected_key = selected.key if selected else None
        with QSignalBlocker(self.table):
            if items_changed:
                self.table.setRowCount(len(display_rows))
            selected_row = 0
            for index, (item, values, reason) in enumerate(display_rows):
                if item.key == selected_key:
                    selected_row = index
                for column, value in enumerate(values):
                    cell = self.table.item(index, column)
                    if cell is None:
                        cell = QTableWidgetItem()
                        self.table.setItem(index, column, cell)
                    if cell.text() != value:
                        cell.setText(value)
                    if column == len(values) - 1:
                        cell.setToolTip(reason)
                        healthy = value in ("Streaming", "Polling")
                        cell.setForeground(QColor("#22835b" if healthy else "#6b8087"))
                    elif column == 6:
                        cell.setToolTip(value)
            if items_changed and display_rows:
                self.table.selectRow(selected_row)
        if items_changed:
            visible_rows = min(len(display_rows), 6)
            row_height = self.table.verticalHeader().defaultSectionSize()
            self.table.setFixedHeight(
                self.table.horizontalHeader().sizeHint().height() + row_height * visible_rows + 2
            )
            self.table.setVisible(bool(display_rows))
            self.empty.setVisible(not display_rows)
        self._show_feed_reason()

    def _show_feed_reason(self) -> None:
        rows = self.table.selectionModel().selectedRows()
        status = self.table.item(rows[0].row(), self.table.columnCount() - 1) if rows else None
        reason = (
            status.toolTip()
            if status is not None and status.text() not in ("Streaming", "Polling")
            else ""
        )
        self.feed_reason.setText(reason)
        self.feed_reason.setVisible(bool(reason))
