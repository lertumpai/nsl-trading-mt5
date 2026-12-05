"""Qt plan editor and offline replay workspace."""

from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from time import time

from PySide6.QtCore import QDate, QDateTime, QSignalBlocker, Qt, QTimer, QTimeZone, Slot
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDateEdit,
    QDateTimeEdit,
    QDialog,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QScrollArea,
    QSlider,
    QSpinBox,
    QTableWidgetItem,
    QTabWidget,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from .gui_chart import PriceChart
from .gui_practice import PracticePage
from .gui_state import DesktopSnapshot, supported_minutes
from .gui_widgets import button, card, label, table
from .models import CHART_TIMEFRAMES, Product, SessionState
from .opening_range import EXPIRY_MINUTES, FRAME, NEW_YORK, OpeningRangeStrategy, USOpenSession
from .plans import PlanSettings, RiskLimits, Strategy, StrategyParameters, TradePlan
from .replay import ReplayReport
from .replay_workspace import RecordingMarket, ReplayChartResult, ReplaySelection, ReplayView
from .technical import FocusStrategy
from .turbo_backtest import (
    DEFAULT_SYMBOLS,
    PAYOUT,
    STARTING_FUNDS,
    BacktestReport,
    BacktestRequest,
    capital_after_losses,
)
from .turbo_report import render_report, write_report
from .watch_rank import WATCH_SYMBOLS

UTC = QTimeZone.utc()
BANGKOK = QTimeZone(b"Asia/Bangkok")
LOG_PAGE_SIZE = 200


def _integer(value: int, low: int, high: int) -> QSpinBox:
    field = QSpinBox()
    field.setRange(low, high)
    field.setValue(value)
    return field


def _money(value: float, low: float, high: float, places: int = 2) -> QDoubleSpinBox:
    field = QDoubleSpinBox()
    field.setDecimals(places)
    field.setRange(low, high)
    field.setValue(value)
    return field


def _decimal(field: QDoubleSpinBox) -> Decimal:
    return Decimal(str(field.value()))


def _utc(at: int, fmt: str) -> str:
    return QDateTime.fromSecsSinceEpoch(at, UTC).toString(fmt)


def _scroll(widget: QWidget) -> QScrollArea:
    area = QScrollArea()
    area.setFrameShape(QFrame.Shape.NoFrame)
    area.setWidgetResizable(True)
    area.setWidget(widget)
    return area


class PlansPage(QWidget):
    def __init__(self, worker):
        super().__init__()
        self.setStyleSheet("""
            QSpinBox, QDoubleSpinBox, QDateTimeEdit {
                background: white; border: 1px solid #d9e3e5; border-radius: 6px;
                padding: 4px 8px;
            }
            QProgressBar {
                background: #edf5f1; border: 1px solid #d9e3e5; border-radius: 5px;
                text-align: center; min-height: 18px;
            }
            QProgressBar::chunk { background: #a7d3c2; border-radius: 4px; }
        """)
        self.worker = worker
        self.view: ReplayView | None = None
        self.editing: TradePlan | None = None
        self.report: ReplayReport | None = None
        self.backtest_report: BacktestReport | None = None
        self.backtest_recordings: tuple[Path, ...] = ()
        self._replay_candles = None
        self.pending: str | None = None
        self.running = False
        self.log_page = 0
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.message = label("", "muted", wrap=True)
        layout.addWidget(self.message)
        self.snapshot = DesktopSnapshot()
        self._market_signature = ()
        self._replay_range_key = None
        self.delete_dialog: QMessageBox | None = None
        self.tabs = QTabWidget()
        self.tabs.addTab(self._plans_tab(), "Plans")
        self.tabs.addTab(self._replay_tab(), "Replay")
        self.tabs.addTab(self._backtest_tab(), "Backtest")
        self.run_dialog = QDialog(self)
        self.run_dialog.setWindowTitle("Run plans on IQ Option Practice")
        self.run_dialog.resize(1150, 680)
        self.practice = PracticePage(worker)
        QVBoxLayout(self.run_dialog).addWidget(self.practice)
        layout.addWidget(self.tabs, 1)
        self.worker.completed.connect(self._completed)
        self.worker.replay_progress.connect(self._progress)
        self._controls()

    def _plans_tab(self) -> QWidget:
        page = QWidget()
        layout = QHBoxLayout(page)
        listing, left = card()
        actions = QHBoxLayout()
        self.new_plan = button("New plan")
        self.new_plan.clicked.connect(lambda: self._edit(None))
        self.demo_plans = button("Add demo plans")
        self.demo_plans.clicked.connect(lambda: self._request("plans_demo"))
        actions.addWidget(self.new_plan)
        actions.addWidget(self.demo_plans)
        self.delete_plan = button("Delete plan…")
        self.delete_plan.clicked.connect(self._delete)
        actions.addWidget(self.delete_plan)
        run_plans = button("Run plans…", primary=True)
        run_plans.clicked.connect(self.open_run)
        actions.addWidget(run_plans)
        actions.addStretch()
        left.addLayout(actions)
        self.plan_table = table(["PLAN", "MARKET", "VERSION", "STRATEGY"])
        header = self.plan_table.horizontalHeader()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Fixed)
        self.plan_table.setColumnWidth(2, 72)
        self.plan_table.itemSelectionChanged.connect(self._choose_plan)
        left.addWidget(self.plan_table, 1)
        layout.addWidget(listing, 1)

        self.editor, right = card()
        right.addWidget(label("Plan settings", "cardTitle"))
        form = QFormLayout()
        self.plan_name = QLineEdit()
        self.plan_name.setMaxLength(80)
        self.market = QComboBox()
        self.market.currentIndexChanged.connect(self._market_changed)
        self.timeframe = QComboBox()
        self.expiry = QComboBox()
        self.strategy = QComboBox()
        self.strategy.addItems([item.value for item in Strategy])
        self.fast = _integer(5, 2, 199)
        self.slow = _integer(12, 3, 200)
        self.lookback = _integer(3, 1, 100)
        self.strength = _money(0.1, 0, 10_000, 4)
        self.stake = _money(1, 0.01, 1_000_000)
        self.payout = _money(75, 0, 100)
        self.max_open = _integer(2, 1, 100)
        self.exposure = _money(3, 0.01, 1_000_000)
        self.daily_loss = _money(10, 0.01, 1_000_000)
        self.cooldown = _integer(0, 0, 86_400)
        for title, widget in (
            ("Name", self.plan_name),
            ("Market / product", self.market),
            ("Chart timeframe", self.timeframe),
            ("Order expiry", self.expiry),
            ("Strategy", self.strategy),
            ("Fast SMA bars", self.fast),
            ("Slow SMA bars", self.slow),
            ("Setup lookback bars", self.lookback),
            ("Minimum trend (bps)", self.strength),
            ("Stake", self.stake),
            ("Minimum payout (%)", self.payout),
            ("Max open orders", self.max_open),
            ("Max reserved stake", self.exposure),
            ("Daily loss limit (UTC)", self.daily_loss),
            ("Cooldown (seconds)", self.cooldown),
        ):
            form.addRow(title, widget)
        self.use_minimum_stake = button("Use broker minimum")
        self.use_minimum_stake.clicked.connect(self._apply_broker_stake)
        form.addRow(self.use_minimum_stake)
        right.addLayout(form)
        editor_panel = QVBoxLayout()
        editor_panel.addWidget(_scroll(self.editor), 1)
        footer = QHBoxLayout()
        self.plan_status = label("", "muted", wrap=True)
        footer.addWidget(self.plan_status, 1)
        self.save_plan = button("Save plan", primary=True)
        self.save_plan.clicked.connect(self._save)
        footer.addWidget(self.save_plan)
        editor_panel.addLayout(footer)
        layout.addLayout(editor_panel, 1)
        return page

    def _replay_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        panel, content = card()
        fields = QHBoxLayout()
        self.run_inputs = QWidget()
        row = QHBoxLayout(self.run_inputs)
        row.setContentsMargins(0, 0, 0, 0)
        self.source = QComboBox()
        self.source.addItem("IQ Option history", True)
        self.source.addItem("Local recording", False)
        self.source.setCurrentIndex(1)
        self.source.currentIndexChanged.connect(self._replay_markets)
        self.targets = QComboBox()
        self.targets.setMinimumContentsLength(17)
        self.targets.currentIndexChanged.connect(self._replay_target_changed)
        self.symbol_search = QLineEdit()
        self.symbol_search.setPlaceholderText("Search symbol")
        self.symbol_search.setClearButtonEnabled(True)
        self.symbol_search.textChanged.connect(self._replay_markets)
        self.favorites_only = QCheckBox("Favorites only")
        self.favorites_only.toggled.connect(self._replay_markets)
        self.favorite = button("Add favorite")
        self.favorite.clicked.connect(self._toggle_favorite)
        self.replay_strategy = QComboBox()
        self.replay_strategy.addItems([item.value for item in Strategy])
        self.replay_period = QComboBox()
        self.replay_period.addItem("Custom", False)
        self.replay_period.addItem("US Open · 2h", True)
        for title, widget in (
            ("Price source", self.source),
            ("Search", self.symbol_search),
            ("Market", self.targets),
            ("Session", self.replay_period),
            ("Strategy", self.replay_strategy),
        ):
            field = QVBoxLayout()
            field.addWidget(label(title, "small"))
            field.addWidget(widget)
            row.addLayout(field, 1)
        self.open_recording = button("Open JSON…")
        self.open_recording.clicked.connect(self._pick_recording)
        self.demo_recording = button("Use demo")
        self.demo_recording.clicked.connect(lambda: self._request("plans_dataset", path=None))
        row.addWidget(self.open_recording)
        row.addWidget(self.demo_recording)
        fields.addWidget(self.run_inputs, 1)
        self.run = button("Run replay", primary=True)
        self.run.clicked.connect(self._start)
        self.cancel = button("Cancel")
        self.cancel.clicked.connect(lambda: self.worker.request("plans_replay_cancel"))
        fields.addWidget(self.run)
        fields.addWidget(self.cancel)
        content.addLayout(fields)
        filters = QHBoxLayout()
        self._replay_zone = QTimeZone.systemTimeZone()
        self.replay_from = self._date_input("Replay start date and time")
        self.replay_to = self._date_input("Replay end date and time")
        self.us_date = QDateEdit()
        self.us_date.setAccessibleName("US Open trading date in New York")
        self.us_date.setDisplayFormat("yyyy-MM-dd")
        self.us_date.setCalendarPopup(True)
        self.us_date.dateChanged.connect(self._us_session_hint)
        self.us_inputs = QWidget()
        us_dates = QHBoxLayout(self.us_inputs)
        us_dates.setContentsMargins(0, 0, 0, 0)
        us_dates.addWidget(label("New York date", "small"))
        us_dates.addWidget(self.us_date)
        self.session_hint = label("", "small")
        us_dates.addWidget(self.session_hint)
        self.us_inputs.hide()
        self.custom_inputs = QWidget()
        custom_dates = QHBoxLayout(self.custom_inputs)
        custom_dates.setContentsMargins(0, 0, 0, 0)
        custom_dates.addWidget(label("From", "small"))
        custom_dates.addWidget(self.replay_from)
        custom_dates.addWidget(label("To", "small"))
        custom_dates.addWidget(self.replay_to)
        custom_dates.addWidget(label(bytes(self._replay_zone.id()).decode(), "small"))
        filters.addWidget(self.favorites_only)
        filters.addWidget(self.favorite)
        filters.addStretch()
        filters.addWidget(self.custom_inputs)
        filters.addWidget(self.us_inputs)
        self.replay_period.currentIndexChanged.connect(self._period_changed)
        content.addLayout(filters)
        self.progress = QProgressBar()
        self.progress.setMaximumHeight(10)
        content.addWidget(self.progress)
        self.dataset = label("", "muted", wrap=True)
        content.addWidget(self.dataset)
        self.run_history = QComboBox()
        self.run_history.setAccessibleName("Saved replay reports")
        self.run_history.currentIndexChanged.connect(self._choose_report)
        content.addWidget(self.run_history)
        self.comparison = table(
            ["STRATEGY", "SIGNALS", "SKIP", "W / L / D", "NET (R)", "DRAWDOWN (R)"]
        )
        self.comparison.horizontalHeader().setFixedHeight(30)
        self.comparison.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.comparison.verticalHeader().setDefaultSectionSize(27)
        self.comparison.setFixedHeight(86)
        self.comparison.setAccessibleName(
            "Compare both Opening Range strategies; select a row to see its chart"
        )
        self.comparison.cellClicked.connect(self._choose_comparison)
        self.comparison.hide()
        content.addWidget(self.comparison)
        body = QHBoxLayout()
        body.setSpacing(14)
        chart_panel = QVBoxLayout()
        decision_panel = QVBoxLayout()
        body.addLayout(chart_panel, 3)
        body.addLayout(decision_panel, 2)
        content.addLayout(body, 1)
        self.replay_chart = PriceChart()
        self.replay_chart.setAccessibleName("Replay candlesticks with trade markers")
        self.replay_chart.clear("Select a market and strategy, then run Replay.")
        chart_panel.addWidget(self.replay_chart, 1)
        self.marker_legend = label(
            "◆ Entry CALL/PUT     ○ Expiry     · Breakout/Retest     ┄ Opening range", "small"
        )
        self.marker_legend.hide()
        chart_panel.addWidget(self.marker_legend)
        playback = QHBoxLayout()
        self.play = button("Play candles")
        self.play.clicked.connect(self._toggle_playback)
        self.playhead = QSlider(Qt.Orientation.Horizontal)
        self.playhead.setAccessibleName("Replay candle position")
        self.playhead.valueChanged.connect(self._seek)
        self.play_position = label("", "small")
        playback.addWidget(self.play)
        playback.addWidget(self.playhead, 1)
        playback.addWidget(self.play_position)
        chart_panel.addLayout(playback)
        self._play_timer = QTimer(self)
        self._play_timer.setInterval(180)
        self._play_timer.timeout.connect(self._next_candle)
        self.summary = label("", wrap=True)
        decision_panel.addWidget(self.summary)
        self.log = table(["TIME (UTC)", "ACTION", "DECISION", "EXPIRY (UTC)", "P/L"])
        self.log.itemSelectionChanged.connect(self._show_event)
        self.log.setMinimumHeight(140)
        decision_panel.addWidget(self.log, 1)
        paging = QHBoxLayout()
        self.previous_log = button("Previous")
        self.previous_log.clicked.connect(lambda: self._change_log_page(-1))
        self.next_log = button("Next")
        self.next_log.clicked.connect(lambda: self._change_log_page(1))
        self.log_page_label = label("", "small")
        paging.addWidget(self.previous_log)
        paging.addWidget(self.next_log)
        paging.addWidget(self.log_page_label)
        paging.addStretch()
        decision_panel.addLayout(paging)
        self.detail = QPlainTextEdit()
        self.detail.setReadOnly(True)
        self.detail.setPlaceholderText("Select a decision to locate its candle.")
        self.detail.setMaximumHeight(58)
        decision_panel.addWidget(self.detail)
        layout.addWidget(_scroll(panel), 1)
        return page

    def _backtest_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        panel, content = card()
        form = QFormLayout()
        self.backtest_symbols = QLineEdit(", ".join(DEFAULT_SYMBOLS))
        self._backtest_prior_symbols: str | None = None
        form.addRow("FX symbols in priority order", self.backtest_symbols)
        self.backtest_sizing = QComboBox()
        self.backtest_sizing.addItem("Fixed stake", False)
        self.backtest_sizing.addItem("Martingale · recover losses + $1", True)
        self.backtest_sizing.addItem("1m Watch · 5 pairs · Martingale", "watch")
        self.backtest_sizing.addItem("EURUSD Focus · 1m · fixed $1", "focus")
        form.addRow("Plan", self.backtest_sizing)
        self.backtest_focus_strategy = QComboBox()
        for strategy in FocusStrategy:
            self.backtest_focus_strategy.addItem(str(strategy), strategy)
        form.addRow("EURUSD entry", self.backtest_focus_strategy)
        self.backtest_decision_model = QComboBox()
        self.backtest_decision_model.addItem("Historical frequency", False)
        self.backtest_decision_model.addItem("Online logistic regression (ML)", True)
        form.addRow("Watch decision model", self.backtest_decision_model)
        self.backtest_bankroll = _money(float(STARTING_FUNDS), 1, 1_000_000)
        form.addRow("Starting bankroll", self.backtest_bankroll)
        self.backtest_payout = _money(float(PAYOUT), 1, 100)
        self.backtest_payout.setSuffix("%")
        form.addRow("Assumed payout", self.backtest_payout)
        self.backtest_min_win = _money(55, 0, 100)
        self.backtest_min_win.setSuffix("%")
        form.addRow("Minimum estimated win chance", self.backtest_min_win)
        self.backtest_max_recovery = _integer(3, -1, 100)
        self.backtest_max_recovery.setSpecialValueText("Unlimited")
        form.addRow("Recovery steps after base stake", self.backtest_max_recovery)
        self.backtest_hours = QComboBox()
        self.backtest_hours.addItem("2 hours · 09:30–11:30 ET", 2)
        self.backtest_hours.addItem("3 hours · 09:30–12:30 ET", 3)
        form.addRow("US Open window", self.backtest_hours)
        self.backtest_every_bar = QCheckBox("Include every ready minute and news windows")
        form.addRow("Every candle", self.backtest_every_bar)
        self.backtest_capital_note = label("", "muted", wrap=True)
        form.addRow("Capital per recovery sequence", self.backtest_capital_note)
        today = datetime.now(NEW_YORK).date()
        self.backtest_from = QDateEdit(QDate(today.year, 1, 1))
        self.backtest_to = QDateEdit(QDate(today.year, today.month, today.day))
        for title, field in (
            ("New York start date", self.backtest_from),
            ("New York end date", self.backtest_to),
        ):
            field.setDisplayFormat("yyyy-MM-dd")
            field.setCalendarPopup(True)
            form.addRow(title, field)
        self.backtest_input = QWidget()
        self.backtest_input.setLayout(form)
        content.addWidget(self.backtest_input)
        self.backtest_plan_note = label("", "muted", wrap=True)
        content.addWidget(self.backtest_plan_note)
        self.backtest_sizing.currentIndexChanged.connect(self._backtest_mode_changed)
        self.backtest_decision_model.currentIndexChanged.connect(self._backtest_mode_changed)
        self.backtest_focus_strategy.currentIndexChanged.connect(self._backtest_mode_changed)
        self.backtest_every_bar.toggled.connect(self._backtest_mode_changed)
        self.backtest_hours.currentIndexChanged.connect(self._backtest_mode_changed)
        self.backtest_max_recovery.valueChanged.connect(self._backtest_mode_changed)
        self.backtest_payout.valueChanged.connect(self._backtest_mode_changed)
        self._backtest_mode_changed()
        buttons = QHBoxLayout()
        self.backtest_pick = button("Open recordings…")
        self.backtest_pick.clicked.connect(self._pick_backtest_recordings)
        self.backtest_broker = button("Use IQ Option history")
        self.backtest_broker.clicked.connect(lambda: self._set_backtest_recordings(()))
        self.backtest_run = button("Run backtest", primary=True)
        self.backtest_run.clicked.connect(self._start_backtest)
        self.backtest_cancel = button("Cancel")
        self.backtest_cancel.clicked.connect(lambda: self.worker.request("plans_replay_cancel"))
        self.backtest_export = button("Export report…")
        self.backtest_export.clicked.connect(self._export_backtest)
        for widget in (
            self.backtest_pick,
            self.backtest_broker,
            self.backtest_run,
            self.backtest_cancel,
            self.backtest_export,
        ):
            buttons.addWidget(widget)
        buttons.addStretch()
        content.addLayout(buttons)
        self.backtest_source = label("IQ Option history", "muted", wrap=True)
        content.addWidget(self.backtest_source)
        self.backtest_progress = QProgressBar()
        self.backtest_progress.setMaximumHeight(10)
        content.addWidget(self.backtest_progress)
        self.backtest_doc = QTextBrowser()
        self.backtest_doc.setOpenExternalLinks(True)
        self.backtest_doc.setAccessibleName("US Open backtest report")
        content.addWidget(self.backtest_doc, 1)
        layout.addWidget(panel, 1)
        return page

    def _backtest_mode_changed(self) -> None:
        mode_value = self.backtest_sizing.currentData()
        watch = mode_value == "watch"
        focus = mode_value == "focus"
        every_bar = watch and self.backtest_every_bar.isChecked()
        self.backtest_decision_model.setEnabled(watch)
        self.backtest_focus_strategy.setEnabled(focus)
        self.backtest_symbols.setEnabled(not focus)
        self.backtest_every_bar.setEnabled(watch)
        self.backtest_min_win.setEnabled(watch and not every_bar)
        self.backtest_max_recovery.setEnabled(watch)
        steps = self.backtest_max_recovery.value()
        payout = _decimal(self.backtest_payout)
        capital = ""
        if watch and steps >= 0:
            lost, stake = capital_after_losses(steps, payout)
            capital = f"{steps} losses cost ${lost:,.2f} · with the next stake ${lost + stake:,.2f}"
        self.backtest_capital_note.setText(capital)
        if focus:
            if self._backtest_prior_symbols is None:
                self._backtest_prior_symbols = self.backtest_symbols.text()
            self.backtest_symbols.setText("EURUSD")
        else:
            if self._backtest_prior_symbols is not None:
                self.backtest_symbols.setText(self._backtest_prior_symbols)
                self._backtest_prior_symbols = None
            if self.backtest_symbols.text() in (
                ", ".join(DEFAULT_SYMBOLS),
                ", ".join(WATCH_SYMBOLS),
            ):
                self.backtest_symbols.setText(
                    ", ".join(WATCH_SYMBOLS if watch else DEFAULT_SYMBOLS)
                )
        mode = (
            "EURUSD · 1m bars and expiry"
            if focus
            else "1m bars and expiry · rank five pairs each minute"
            if watch
            else "5m bars and expiry"
        )
        method = (
            str(self.backtest_focus_strategy.currentData())
            if focus
            else "Online logistic regression"
            if watch and self.backtest_decision_model.currentData()
            else "Bollinger Bands + RSI"
        )
        end_hour = 9 + self.backtest_hours.currentData()
        self.backtest_plan_note.setText(
            f"{method} · US Open 09:30–{end_hour}:30 ET · {mode} · {payout:g}% assumed payout"
        )

    def _set_backtest_recordings(self, paths: tuple[Path, ...]) -> None:
        self.backtest_recordings = paths
        self.backtest_source.setText(
            ", ".join(path.name for path in paths) if paths else "IQ Option history"
        )
        self._controls()

    def _pick_backtest_recordings(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(
            self, "Open backtest recordings", "", "JSON recordings (*.json)"
        )
        if paths:
            self._set_backtest_recordings(tuple(map(Path, paths)))

    def _start_backtest(self) -> None:
        symbols = tuple(
            symbol.strip().upper()
            for symbol in self.backtest_symbols.text().split(",")
            if symbol.strip()
        )
        mode = self.backtest_sizing.currentData()
        watch = mode == "watch"
        every_bar = watch and self.backtest_every_bar.isChecked()
        recovery_steps = self.backtest_max_recovery.value()
        try:
            request = BacktestRequest(
                self.backtest_from.date().toPython(),
                self.backtest_to.date().toPython(),
                symbols,
                payout=_decimal(self.backtest_payout),
                martingale=watch or mode is True,
                starting_funds=_decimal(self.backtest_bankroll),
                watch=watch,
                minimum_win_percent=_decimal(self.backtest_min_win)
                if watch and not every_bar
                else Decimal(0),
                max_recovery_steps=recovery_steps if watch and recovery_steps >= 0 else None,
                session_hours=self.backtest_hours.currentData(),
                every_bar=every_bar,
                machine_learning=watch and bool(self.backtest_decision_model.currentData()),
                focus=FocusStrategy(self.backtest_focus_strategy.currentData())
                if mode == "focus"
                else None,
            )
        except ValueError as error:
            self.message.setText(str(error))
            return
        self.running = self._request(
            "plans_replay_start", request=request, recordings=self.backtest_recordings
        )
        if self.running:
            self._pause_playback()
            self.backtest_progress.setValue(0)
            self.message.setText(
                f"Loading {request.frame // 60}-minute candles and running the US Open backtest…"
            )
            self._controls()

    def _export_backtest(self) -> None:
        if self.backtest_report is None:
            return
        filename, _ = QFileDialog.getSaveFileName(
            self,
            "Export backtest report",
            f"us-open-{self.backtest_report.request.frame // 60}m.md",
            "Markdown (*.md)",
        )
        if filename:
            try:
                paths = write_report(Path(filename), (self.backtest_report,))
            except OSError as error:
                self.message.setText(f"Could not save the backtest report. {error.strerror}")
            else:
                self.message.setText(f"Backtest report and two CSVs saved in {paths[0].parent}.")

    def open(self) -> None:
        if self.view is None and self.pending is None:
            self._request("plans_open")

    def open_run(self) -> None:
        if self.editing:
            self.practice.select_plan(self.editing.plan_id)
        self.run_dialog.show()
        self.run_dialog.raise_()

    def set_snapshot(self, snapshot: DesktopSnapshot) -> None:
        before = bool(self.snapshot.symbols and self.snapshot.state is SessionState.CONNECTED)
        self.snapshot = snapshot
        self.practice.set_snapshot(snapshot)
        after = bool(snapshot.symbols and snapshot.state is SessionState.CONNECTED)
        symbols = self._broker_markets()
        if symbols != self._market_signature:
            self._market_signature = symbols
            self._load_plan_markets()
            if after and not before:
                self.source.setCurrentIndex(0)
            self._replay_markets()
        now = snapshot.now()
        if now is not None and self._replay_range_key == ("broker",):
            latest = QDateTime.fromSecsSinceEpoch(int(now) // 60 * 60, self._replay_zone)
            for editor in (self.replay_from, self.replay_to):
                if latest > editor.maximumDateTime():
                    editor.setMaximumDateTime(latest)
        self._controls()

    def _broker_markets(self) -> tuple[RecordingMarket, ...]:
        if self.snapshot.state is not SessionState.CONNECTED:
            return ()
        return tuple(
            sorted(
                (
                    RecordingMarket(
                        (s.active_id, s.symbol, s.product),
                        tuple(dict(CHART_TIMEFRAMES).values()),
                        supported_minutes(s),
                        otc=s.otc,
                    )
                    for s in self.snapshot.symbols
                    if supported_minutes(s)
                ),
                key=lambda entry: (entry.key[1], entry.key[2]),
            )
        )

    def _load_plan_markets(self) -> None:
        current = self.market.currentData()
        key = current.key if current else None
        markets = self._market_signature or (self.view.markets if self.view else ())
        with QSignalBlocker(self.market):
            self.market.clear()
            for market in markets:
                self.market.addItem(f"{market.key[1]} · {market.key[2].title()}", market)
                if market.key == key:
                    self.market.setCurrentIndex(self.market.count() - 1)
        self._market_options()

    def _replay_markets(self) -> None:
        broker = bool(self.source.currentData())
        previous = self.targets.currentData()
        markets = self._market_signature if broker else (self.view.markets if self.view else ())
        saved = self.view.favorites if self.view else frozenset()
        query = self.symbol_search.text().strip().casefold()
        with QSignalBlocker(self.targets):
            self.targets.clear()
            for market in markets:
                _, symbol, product = market.key
                favorite = (symbol.casefold(), product) in saved
                if (
                    product is not Product.BINARY
                    or (
                        self.replay_period.currentData()
                        and (
                            market.otc
                            or FRAME not in market.timeframes
                            or EXPIRY_MINUTES not in market.expiries
                        )
                    )
                    or query not in symbol.casefold()
                    or (self.favorites_only.isChecked() and not favorite)
                ):
                    continue
                self.targets.addItem(f"{'★ ' if favorite else ''}{symbol}", market.key)
                if market.key == previous:
                    self.targets.setCurrentIndex(self.targets.count() - 1)
            if self.targets.count() and self.targets.currentIndex() < 0:
                self.targets.setCurrentIndex(0)
        if broker:
            self.dataset.setText(
                "IQ Option candles. Simulated fills use candle prices and current product settings."
                if markets
                else "Connect to IQ Option to load historical candles."
            )
        elif self.view:
            source = "Synthetic demo" if self.view.synthetic else "Local recording"
            self.dataset.setText(f"{source} · {self.view.dataset_name}")
        self._replay_target_changed()

    def _period_changed(self) -> None:
        us_open = bool(self.replay_period.currentData())
        self.custom_inputs.setVisible(not us_open)
        self.us_inputs.setVisible(us_open)
        self.replay_strategy.clear()
        if us_open:
            self.replay_strategy.addItem("Compare both")
            self.replay_strategy.addItems([strategy.value for strategy in OpeningRangeStrategy])
        else:
            self.replay_strategy.addItems([strategy.value for strategy in Strategy])
        self._replay_range_key = None
        self._replay_markets()

    def _us_session_hint(self) -> None:
        market = self.targets.currentData()
        if market is None:
            self.session_hint.clear()
            return
        try:
            session = USOpenSession.for_date(self.us_date.date().toPython(), market[1])
        except ValueError as error:
            self.session_hint.setText(str(error))
        else:
            start = QDateTime.fromSecsSinceEpoch(session.start, BANGKOK).toString("HH:mm")
            end = QDateTime.fromSecsSinceEpoch(session.end, BANGKOK).toString("HH:mm")
            self.session_hint.setText(
                f"{start}–{end} ICT · {'New York FX' if session.fx else 'US cash open'}"
            )

    def _date_input(self, name: str) -> QDateTimeEdit:
        editor = QDateTimeEdit()
        editor.setTimeZone(self._replay_zone)
        editor.setDisplayFormat("yyyy-MM-dd HH:mm")
        editor.setCalendarPopup(True)
        editor.setAccessibleName(name)
        return editor

    def _replay_target_changed(self) -> None:
        key = self.targets.currentData()
        broker = bool(self.source.currentData())
        selected = next((m for m in self.view.markets if m.key == key), None) if self.view else None
        range_key = (
            ("broker",) if broker else (self.view.dataset_id, selected.key) if selected else None
        )
        if range_key is not None and range_key != self._replay_range_key:
            self._replay_range_key = range_key
            if broker:
                bound = int(self.snapshot.now() or time()) // 60 * 60
                earliest, start, end = 60, bound - 8 * 60 * 60, bound
            elif selected.start is not None and selected.end is not None:
                earliest, bound = selected.start, selected.end
                start, end = earliest, bound
            else:
                earliest = start = end = bound = int(time())
            for editor, at in ((self.replay_from, start), (self.replay_to, end)):
                editor.setDateTimeRange(
                    QDateTime.fromSecsSinceEpoch(earliest, self._replay_zone),
                    QDateTime.fromSecsSinceEpoch(bound, self._replay_zone),
                )
                editor.setDateTime(QDateTime.fromSecsSinceEpoch(at, self._replay_zone))
            day = datetime.fromtimestamp(bound, NEW_YORK)
            date = day.date()
            if broker and (day.hour, day.minute) < (11, 30):
                date -= timedelta(days=1)
            while date.weekday() >= 5:
                date -= timedelta(days=1)
            self.us_date.setDate(QDate(date.year, date.month, date.day))
        if not self.targets.count():
            self.targets.setPlaceholderText(
                "No regular Binary markets with 5m data"
                if self.replay_period.currentData()
                else "No matching Binary symbols"
            )
        self._us_session_hint()
        self._controls()

    def _toggle_favorite(self) -> None:
        market = self.targets.currentData()
        if market is not None and self.view is not None:
            saved = (market[1].casefold(), market[2]) in self.view.favorites
            self._request("plans_favorite", market=market, enabled=not saved)

    def _request(self, operation: str, **values: object) -> bool:
        if self.pending is not None:
            return False
        if not self.worker.request(operation, **values):
            self.message.setText("The desktop worker is unavailable.")
            return False
        self.pending = operation
        self._controls()
        return True

    def _controls(self) -> None:
        idle = self.view is not None and self.pending is None and not self.running
        self.new_plan.setEnabled(idle)
        self.demo_plans.setEnabled(idle and self.view.synthetic)
        editing = self.editing
        active = self.snapshot.practice
        running_plan = bool(
            editing
            and active.running
            and any(target[0] == editing.plan_id for target in active.targets)
        )
        self.delete_plan.setEnabled(bool(idle and editing and self.delete_dialog is None))
        self.delete_plan.setToolTip(
            "Deleting stops this plan from submitting new orders." if running_plan else ""
        )
        self.editor.setEnabled(idle)
        self.save_plan.setEnabled(idle)
        live = self._broker_symbol()
        self.use_minimum_stake.setEnabled(bool(idle and live and live.min_stake is not None))
        self.plan_table.setEnabled(idle)
        self.run_inputs.setEnabled(idle)
        self.run.setEnabled(idle and self.targets.count() > 0)
        market = self.targets.currentData()
        saved = bool(
            market and self.view and (market[1].casefold(), market[2]) in self.view.favorites
        )
        self.favorite.setText("Remove favorite" if saved else "Add favorite")
        self.favorite.setEnabled(bool(idle and market))
        self.favorites_only.setEnabled(idle)
        self.replay_from.setEnabled(idle and market is not None)
        self.replay_to.setEnabled(idle and market is not None)
        self.us_date.setEnabled(idle and market is not None)
        self.comparison.setEnabled(idle)
        self.cancel.setEnabled(self.running and self.pending is None)
        self.backtest_input.setEnabled(idle)
        self.backtest_pick.setEnabled(idle)
        self.backtest_broker.setEnabled(idle and bool(self.backtest_recordings))
        self.backtest_run.setEnabled(
            idle
            and (bool(self.backtest_recordings) or self.snapshot.state is SessionState.CONNECTED)
        )
        self.backtest_cancel.setEnabled(self.running and self.pending is None)
        self.backtest_export.setEnabled(idle and self.backtest_report is not None)
        self.run_history.setEnabled(idle and self.run_history.count() > 0)
        self.play.setEnabled(idle and self._replay_candles is not None)
        self.playhead.setEnabled(idle and self._replay_candles is not None)
        self.previous_log.setEnabled(self.log_page > 0)
        self.next_log.setEnabled(
            self.report is not None
            and (self.log_page + 1) * LOG_PAGE_SIZE < len(self.report.events)
        )

    def _pick_recording(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "Open replay recording", "", "JSON recordings (*.json)"
        )
        if path:
            self.source.setCurrentIndex(1)
            self._request("plans_dataset", path=path)

    def _market_options(self) -> None:
        self.timeframe.clear()
        self.expiry.clear()
        item = self.market.currentData()
        if item is None:
            return
        for size in item.timeframes:
            text = next(title for title, seconds in CHART_TIMEFRAMES if size == seconds)
            self.timeframe.addItem(text, size)
        expiries = item.expiries or ((1,) if item.key[2] is Product.TURBO else (15,))
        for minutes in expiries:
            self.expiry.addItem(f"{minutes}m", minutes)

    def _broker_symbol(self):
        market = self.market.currentData()
        return next(
            (
                symbol
                for symbol in self.snapshot.symbols
                if market is not None
                and (symbol.active_id, symbol.symbol, symbol.product) == market.key
            ),
            None,
        )

    def _market_changed(self) -> None:
        self._market_options()
        if self.editing is None:
            self._apply_broker_stake()
        self._controls()

    def _apply_broker_stake(self) -> None:
        market = self._broker_symbol()
        if market is not None and market.min_stake is not None:
            minimum = float(market.min_stake)
            self.stake.setValue(minimum)
            self.exposure.setValue(max(self.exposure.value(), minimum * self.max_open.value()))
            self.daily_loss.setValue(max(self.daily_loss.value(), minimum * self.max_open.value()))

    def _choose_plan(self) -> None:
        selection = self.plan_table.selectionModel().selectedRows()
        if self.view is not None and selection:
            self._edit(self.view.plans[selection[0].row()])

    def _edit(self, plan: TradePlan | None) -> None:
        self.editing = plan
        if plan is None:
            with QSignalBlocker(self.plan_table):
                self.plan_table.clearSelection()
        self.plan_name.setText(plan.name if plan else "")
        settings = plan.settings if plan else None
        markets = self._market_signature or self.view.markets
        keys = {market.key for market in markets}
        if settings and settings.market_key not in keys:
            markets = (
                *markets,
                RecordingMarket(
                    settings.market_key, (settings.timeframe,), (settings.expiry_minutes,)
                ),
            )
        with QSignalBlocker(self.market):
            self.market.clear()
            for index, market in enumerate(markets):
                self.market.addItem(f"{market.key[1]} · {market.key[2].title()}", market)
                if settings and market.key == settings.market_key:
                    self.market.setCurrentIndex(index)
        self._market_options()
        if settings:
            if self.timeframe.findData(settings.timeframe) < 0:
                self.timeframe.addItem(f"{settings.timeframe}s · unavailable", settings.timeframe)
            if self.expiry.findData(settings.expiry_minutes) < 0:
                self.expiry.addItem(
                    f"{settings.expiry_minutes}m · not recorded", settings.expiry_minutes
                )
            self.timeframe.setCurrentIndex(self.timeframe.findData(settings.timeframe))
            self.expiry.setCurrentIndex(self.expiry.findData(settings.expiry_minutes))
        self.strategy.setCurrentText(
            settings.strategy.value if settings else Strategy.PULLBACK.value
        )
        params = settings.parameters if settings else StrategyParameters()
        risk = settings.risk if settings else RiskLimits()
        for field, value in (
            (self.fast, params.fast),
            (self.slow, params.slow),
            (self.lookback, params.lookback),
            (self.strength, float(params.trend_bps)),
            (self.stake, float(risk.stake)),
            (self.payout, float(risk.minimum_payout)),
            (self.max_open, risk.max_open),
            (self.exposure, float(risk.max_exposure)),
            (self.daily_loss, float(risk.daily_loss)),
            (self.cooldown, risk.cooldown_seconds),
        ):
            field.setValue(value)
        if plan is None:
            self._apply_broker_stake()
        self.plan_status.setText(f"Version {plan.version}" if plan else "New plan")
        self._controls()

    def _save(self) -> None:
        market = self.market.currentData()
        if market is None:
            self.message.setText("Select a market.")
            return
        try:
            params = StrategyParameters(
                self.fast.value(), self.slow.value(), self.lookback.value(), _decimal(self.strength)
            )
            risk = RiskLimits(
                _decimal(self.stake),
                _decimal(self.payout),
                self.max_open.value(),
                _decimal(self.exposure),
                _decimal(self.daily_loss),
                self.cooldown.value(),
            )
            settings = PlanSettings(
                *market.key,
                self.timeframe.currentData(),
                self.expiry.currentData(),
                Strategy(self.strategy.currentText()),
                params,
                risk,
            )
        except ValueError as error:
            self.message.setText(str(error))
            return
        self._request(
            "plans_save",
            name=self.plan_name.text(),
            settings=settings,
            plan_id=self.editing.plan_id if self.editing else None,
            expected_version=self.editing.version if self.editing else None,
        )

    def _delete(self) -> None:
        plan = self.editing
        if plan is None or self.delete_dialog is not None:
            return
        dialog = QMessageBox(
            QMessageBox.Icon.Warning,
            "Delete plan",
            f"Delete {plan.name}? The plan will stop submitting orders and its history will be kept.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            self,
        )
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.setDefaultButton(QMessageBox.StandardButton.Cancel)
        dialog.button(QMessageBox.StandardButton.Yes).setText("Delete plan")
        dialog.finished.connect(lambda result: self._finish_delete(result, plan))
        self.delete_dialog = dialog
        self._controls()
        dialog.open()

    def _finish_delete(self, result: int, plan: TradePlan) -> None:
        self.delete_dialog = None
        if result == QMessageBox.StandardButton.Yes:
            self._request("plans_archive", plan_id=plan.plan_id, expected_version=plan.version)
        self._controls()

    def _start(self) -> None:
        market = self.targets.currentData()
        if market is None:
            return
        broker = bool(self.source.currentData())
        if self.replay_period.currentData():
            strategy = (
                OpeningRangeStrategy(self.replay_strategy.currentText())
                if self.replay_strategy.currentIndex() > 0
                else None
            )
            request = ReplaySelection(
                market, strategy, broker, us_date=self.us_date.date().toPython()
            )
            try:
                session = request.us_session()
            except ValueError as error:
                self.message.setText(str(error))
                return
            if broker and session.end > (self.snapshot.now() or time()):
                self.message.setText("Select a finished US Open session.")
                return
        else:
            start = self.replay_from.dateTime().toSecsSinceEpoch()
            end = self.replay_to.dateTime().toSecsSinceEpoch()
            if end <= start:
                self.message.setText("The Replay end time must be after the start time.")
                return
            request = ReplaySelection(
                market, Strategy(self.replay_strategy.currentText()), broker, start, end
            )
        self.running = self._request("plans_replay_start", request=request)
        if self.running:
            self._pause_playback()
            self.progress.setValue(0)
            self.message.setText("Loading candles and running Replay…")
        self._controls()

    def _choose_report(self) -> None:
        run_id = self.run_history.currentData()
        if run_id:
            self._request("plans_report", run_id=run_id)

    def _choose_comparison(self, row: int, _column: int) -> None:
        item = self.comparison.item(row, 0)
        if item:
            self.run_history.setCurrentIndex(
                self.run_history.findData(item.data(Qt.ItemDataRole.UserRole))
            )

    def _show_comparison(self, report: ReplayReport) -> None:
        peers = (
            [item for item in self.view.reports if item.comparison_id == report.comparison_id]
            if self.view and report.comparison_id
            else []
        )
        self.comparison.setVisible(len(peers) > 1)
        self.comparison.setRowCount(len(peers))
        for row, peer in enumerate(
            sorted(peers, key=lambda item: item.strategy != OpeningRangeStrategy.PULLBACK)
        ):
            m = peer.metrics
            for column, value in enumerate(
                (
                    peer.strategy,
                    m.signals,
                    m.skipped,
                    f"{m.wins} / {m.losses} / {m.draws}",
                    f"{m.net_pnl:+.2f}",
                    f"{m.drawdown:.2f}",
                )
            ):
                self.comparison.setItem(row, column, QTableWidgetItem(str(value)))
            self.comparison.item(row, 0).setData(Qt.ItemDataRole.UserRole, peer.run_id)
            if peer.run_id == report.run_id:
                self.comparison.selectRow(row)

    @Slot(int, str)
    def _progress(self, percent: int, name: str) -> None:
        self.backtest_progress.setValue(percent)
        self.progress.setValue(percent)
        self.message.setText(f"Replaying {name}…")

    def _update_view(self, view: ReplayView, *, show_latest: bool = False) -> None:
        new_data = self.view is None or self.view.dataset_id != view.dataset_id
        self.view = view
        self.practice.set_plans(view)
        self._load_plan_markets()
        self._replay_markets()
        key = view.saved_plan_id or (self.editing.plan_id if self.editing else None)
        with QSignalBlocker(self.plan_table):
            self.plan_table.clearSelection()
            self.plan_table.setRowCount(len(view.plans))
            for row, plan in enumerate(view.plans):
                settings = plan.settings
                for col, value in enumerate(
                    (
                        plan.name,
                        f"{settings.symbol} · {settings.product.title()}",
                        str(plan.version),
                        plan.settings.strategy.value,
                    )
                ):
                    self.plan_table.setItem(row, col, QTableWidgetItem(value))
                    self.plan_table.item(row, col).setToolTip(value)
                if plan.plan_id == key:
                    self.plan_table.selectRow(row)
        if (
            new_data
            or view.saved_plan_id
            or (key and not any(p.plan_id == key for p in view.plans))
        ):
            self._edit(next((plan for plan in view.plans if plan.plan_id == key), None))
        current = self.run_history.currentData()
        with QSignalBlocker(self.run_history):
            self.run_history.clear()
            for report in view.reports:
                self.run_history.addItem(
                    f"{report.plan_name} · v{report.plan_version} · {report.status} · {_utc(report.created_at, 'MM-dd HH:mm:ss')}",
                    report.run_id,
                )
            index = self.run_history.findData(current)
            if not show_latest and index >= 0:
                self.run_history.setCurrentIndex(index)
        if view.reports and (show_latest or self.report is None):
            self._choose_report()

    def _show_report(self, result: ReplayChartResult) -> None:
        report = self.report = result.report
        self._show_comparison(report)
        self.marker_legend.setVisible(report.us_open)
        self._pause_playback()
        self._replay_candles = result.candles if result.candles and result.candles.candles else None
        if self._replay_candles is not None:
            length = len(self._replay_candles.candles)
            with QSignalBlocker(self.playhead):
                self.playhead.setRange(1, length)
                self.playhead.setValue(length)
            self.replay_chart.reset_view()
            self.replay_chart.opening_range = report.opening_range
            self.replay_chart.bangkok_time = report.us_open
            self.replay_chart.replay_markers = {}
            for event in report.events:
                if event.action in ("CALL", "PUT", "Win", "Loss", "Draw", "Breakout", "Retest"):
                    self.replay_chart.replay_markers.setdefault(event.at, []).append(event)
            self._seek(length)
        else:
            self.play_position.clear()
            self.replay_chart.clear("Candle source unavailable for this earlier report.")
        self.log_page = 0
        metrics = report.metrics
        evidence = "Synthetic recording" if report.synthetic else "Recorded data"
        stamp = "yyyy-MM-dd HH:mm:ss"
        dates = f"{self._report_time(report.window.start, 'yyyy-MM-dd HH:mm')} – {self._report_time(report.window.end, 'HH:mm' if report.us_open else 'yyyy-MM-dd HH:mm')}"
        criteria = report.criteria
        if report.us_open:
            estimate = (
                "Candle proxy · current product settings"
                if criteria.allow_candle_proxies
                else evidence
            )
            self.summary.setText(
                f"{report.status} · {estimate}\n{dates}\n"
                f"Signals {metrics.signals} · Skipped {metrics.skipped} · Settled {metrics.settled}\n"
                f"Net P/L {metrics.net_pnl:+.2f} R · Drawdown {metrics.drawdown:.2f} R · Coverage {metrics.coverage:.0f}%"
            )
        else:
            self.summary.setText(
                f"{report.status} · {evidence} · {report.dataset_name}\n{report.reason}\n{dates}\n"
                f"Signals {metrics.signals} · Skipped {metrics.skipped} · Settled {metrics.settled} · Unresolved {metrics.unresolved}\n"
                f"Net P/L {metrics.net_pnl} · Drawdown {metrics.drawdown} · Coverage {metrics.coverage:.2f}% · Estimated settlements {metrics.estimated_settlements}"
            )
        self.summary.setToolTip(
            f"{report.reason}\nCalibration starts {_utc(report.window.calibration_start, stamp)} UTC.\n"
            f"Win {metrics.wins} · Loss {metrics.losses} · Draw {metrics.draws}\n"
            f"Criteria: ≥ {criteria.min_settled} settlements, ≥ {criteria.min_coverage}% coverage, "
            f"net P/L ≥ {criteria.min_net_pnl}, drawdown ≤ {criteria.max_drawdown}."
        )
        self._render_log()

    def _report_time(self, at: int, fmt: str) -> str:
        zone = BANGKOK if self.report.us_open else UTC
        return QDateTime.fromSecsSinceEpoch(at, zone).toString(fmt) + (
            " ICT" if self.report.us_open else " UTC"
        )

    def _pause_playback(self) -> None:
        self._play_timer.stop()
        self.play.setText("Play candles")

    def _toggle_playback(self) -> None:
        if self._play_timer.isActive():
            self._pause_playback()
            return
        if self.playhead.value() == self.playhead.maximum():
            candles = self._replay_candles.candles
            start = next(
                (i for i, candle in enumerate(candles) if candle.end >= self.report.window.start), 0
            )
            self.playhead.setValue(max(1, start + 1))
        self.play.setText("Pause")
        self._play_timer.start()

    def _next_candle(self) -> None:
        if self.playhead.value() >= self.playhead.maximum():
            self._pause_playback()
        else:
            self.playhead.setValue(self.playhead.value() + 1)

    def _seek(self, count: int) -> None:
        if self._replay_candles is None or count < 1:
            return
        candles = self._replay_candles.candles[:count]
        self.replay_chart.offset = 0
        self.replay_chart.replay_focus = None
        self.replay_chart.set_series(replace(self._replay_candles, candles=candles))
        self.play_position.setText(
            f"{count}/{len(self._replay_candles.candles)} · {self._report_time(candles[-1].end, 'HH:mm:ss')}"
        )

    def _change_log_page(self, delta: int) -> None:
        self.log_page += delta
        self._render_log()
        self._controls()

    def _render_log(self) -> None:
        events = self.report.events
        start = self.log_page * LOG_PAGE_SIZE
        current = events[start : start + LOG_PAGE_SIZE]
        self.log.setHorizontalHeaderLabels(["TIME", "ACTION", "DECISION", "EXPIRY", "P/L"])
        with QSignalBlocker(self.log):
            self.log.clearSelection()
            self.log.setRowCount(len(current))
            for row, event in enumerate(current):
                values = (
                    self._report_time(event.at, "MM-dd HH:mm:ss"),
                    event.action,
                    event.code,
                    self._report_time(event.expiry_at, "HH:mm:ss")
                    if event.expiry_at is not None
                    else "—",
                    str(event.pnl) if event.pnl is not None else "—",
                )
                for col, value in enumerate(values):
                    self.log.setItem(row, col, QTableWidgetItem(value))
        self.log_page_label.setText(
            f"{start + 1}–{start + len(current)} / {len(events)}" if current else "0 events"
        )
        self.detail.clear()

    def _show_event(self) -> None:
        row = self.log.currentRow()
        if self.report is not None and row >= 0:
            event = self.report.events[self.log_page * LOG_PAGE_SIZE + row]
            self.detail.setPlainText(event.detail)
            if self._replay_candles is not None:
                index = next(
                    (
                        i
                        for i, candle in enumerate(self._replay_candles.candles)
                        if candle.end == event.at
                    ),
                    None,
                )
                if index is not None and index >= self.playhead.value():
                    self._pause_playback()
                    self.playhead.setValue(index + 1)
            self.replay_chart.focus_replay_time(event.at)

    @Slot(str, object, object)
    def _completed(self, operation: str, value: object, error: object) -> None:
        if not operation.startswith("plans_"):
            return
        if self.pending == operation:
            self.pending = None
        if operation == "plans_replay_done" and self.pending == "plans_replay_start":
            self.pending = None
        if operation == "plans_replay_done" or (operation == "plans_replay_start" and error):
            self.running = False
        if isinstance(value, ReplayView):
            self._update_view(value, show_latest=operation == "plans_replay_done")
        elif isinstance(value, ReplayChartResult):
            self._show_report(value)
        elif isinstance(value, BacktestReport):
            self.backtest_report = value
            self.backtest_doc.setMarkdown(render_report((value,)))
        if error:
            self.message.setText(error[1])
        elif operation == "plans_save":
            self.message.setText("Plan saved.")
        elif operation == "plans_archive":
            self.message.setText("Plan deleted. Its history remains available.")
        elif isinstance(value, BacktestReport):
            self.message.setText("Backtest finished. You can export its report and CSVs.")
        elif operation == "plans_replay_done":
            self.message.setText(
                "Replay finished. Select any saved report to inspect its decisions."
            )
        elif operation in ("plans_open", "plans_dataset", "plans_demo"):
            self.message.setText("Choose a saved plan or open Replay.")
        self._controls()
