"""Qt plan editor and offline replay workspace."""

from decimal import Decimal

from PySide6.QtCore import QDateTime, QSignalBlocker, Qt, QTimeZone, Slot
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDateTimeEdit,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLineEdit,
    QPlainTextEdit,
    QProgressBar,
    QScrollArea,
    QSpinBox,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from .gui_observe import ObserveControls
from .gui_widgets import button, card, label, table
from .models import CHART_TIMEFRAMES, Product
from .plans import PlanSettings, RiskLimits, Strategy, StrategyParameters, TradePlan
from .replay import ReplayCriteria, ReplayReport, ReplayWindow
from .replay_workspace import RecordingMarket, ReplayRequest, ReplayView

UTC = QTimeZone.utc()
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


def _date_field() -> QDateTimeEdit:
    field = QDateTimeEdit()
    field.setTimeZone(UTC)
    field.setDisplayFormat("yyyy-MM-dd HH:mm:ss")
    field.setCalendarPopup(True)
    return field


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
        self.pending: str | None = None
        self.running = False
        self.log_page = 0
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.message = label("", "muted", wrap=True)
        layout.addWidget(self.message)
        self.tabs = QTabWidget()
        self.tabs.addTab(self._plans_tab(), "Plans")
        self.tabs.addTab(self._replay_tab(), "Replay")
        self.observe = ObserveControls(worker)
        self.tabs.addTab(self.observe, "Observe")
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
        observe = button("Observe…")
        observe.clicked.connect(self._open_observe)
        actions.addWidget(observe)
        actions.addStretch()
        left.addLayout(actions)
        self.plan_table = table(["PLAN", "MARKET", "VERSION", "REPLAY"])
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
        self.market.currentIndexChanged.connect(self._market_options)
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
        layout = QHBoxLayout(page)
        self.run_inputs, left = card()
        self.dataset = label("Recording", "cardTitle", wrap=True)
        left.addWidget(self.dataset)
        files_row = QHBoxLayout()
        self.open_recording = button("Open JSON…")
        self.open_recording.clicked.connect(self._pick_recording)
        self.demo_recording = button("Use demo")
        self.demo_recording.clicked.connect(lambda: self._request("plans_dataset", path=None))
        files_row.addWidget(self.open_recording)
        files_row.addWidget(self.demo_recording)
        left.addLayout(files_row)
        fields = QFormLayout()
        self.targets = QComboBox()
        self.targets.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.targets.setMinimumContentsLength(17)
        self.calibration = _date_field()
        self.start = _date_field()
        self.end = _date_field()
        self.funds = _money(100, 0.01, 1_000_000)
        self.min_settled = _integer(3, 1, 100_000)
        self.coverage = _money(70, 0, 100)
        self.net_floor = _money(-10, -1_000_000, 1_000_000)
        self.drawdown = _money(15, 0, 1_000_000)
        for title, widget in (
            ("Plans", self.targets),
            ("Calibration starts (UTC)", self.calibration),
            ("Evaluate from (UTC)", self.start),
            ("Evaluate until (UTC)", self.end),
            ("Starting funds / plan", self.funds),
            ("Minimum settlements", self.min_settled),
            ("Minimum coverage (%)", self.coverage),
            ("Minimum net P/L", self.net_floor),
            ("Maximum drawdown", self.drawdown),
        ):
            fields.addRow(title, widget)
        left.addLayout(fields)
        self.proxies = QCheckBox("Allow candle open / close price estimates")
        left.addWidget(self.proxies)
        left.addStretch()
        scroll = _scroll(self.run_inputs)
        scroll.setFixedWidth(430)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        layout.addWidget(scroll)
        result, right = card()
        commands = QHBoxLayout()
        self.run = button("Run replay", primary=True)
        self.run.clicked.connect(self._start)
        self.cancel = button("Cancel replay")
        self.cancel.clicked.connect(lambda: self.worker.request("plans_replay_cancel"))
        commands.addWidget(self.run)
        commands.addWidget(self.cancel)
        observe = button("Observe…")
        observe.clicked.connect(self._observe_from_report)
        commands.addWidget(observe)
        self.progress = QProgressBar()
        commands.addWidget(self.progress, 1)
        right.addLayout(commands)
        self.run_history = QComboBox()
        self.run_history.setAccessibleName("Saved replay reports")
        self.run_history.currentIndexChanged.connect(self._choose_report)
        right.addWidget(self.run_history)
        self.summary = label("Run a plan to see its report and decision log.", wrap=True)
        self.summary.setMinimumHeight(100)
        right.addWidget(self.summary)
        self.log = table(["TIME (UTC)", "ACTION", "DECISION", "EXPIRY (UTC)", "P/L"])
        self.log.itemSelectionChanged.connect(self._show_event)
        right.addWidget(self.log, 1)
        paging = QHBoxLayout()
        self.previous_log = button("Previous")
        self.previous_log.clicked.connect(lambda: self._change_log_page(-1))
        self.next_log = button("Next")
        self.next_log.clicked.connect(lambda: self._change_log_page(1))
        self.log_page_label = label("", "small")
        self.log_page_label.setMinimumWidth(110)
        paging.addWidget(self.previous_log)
        paging.addWidget(self.log_page_label)
        paging.addWidget(self.next_log)
        paging.addStretch()
        right.addLayout(paging)
        self.detail = QPlainTextEdit()
        self.detail.setReadOnly(True)
        self.detail.setPlaceholderText("Select an event to see the rule and evidence.")
        self.detail.setMaximumHeight(82)
        right.addWidget(self.detail)
        layout.addWidget(result, 1)
        return page

    def open(self) -> None:
        if self.view is None and self.pending is None:
            self._request("plans_open")

    def _open_observe(self) -> None:
        self.tabs.setCurrentWidget(self.observe)
        if self.editing:
            self.observe.select_plan(self.editing.plan_id)

    def _observe_from_report(self) -> None:
        self.tabs.setCurrentWidget(self.observe)
        if self.report:
            self.observe.select_plan(self.report.plan_id)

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
        self.editor.setEnabled(idle)
        self.save_plan.setEnabled(idle)
        self.plan_table.setEnabled(idle)
        self.run_inputs.setEnabled(idle)
        self.run.setEnabled(idle and self.targets.count() > 0)
        self.cancel.setEnabled(self.running and self.pending is None)
        self.run_history.setEnabled(idle and self.run_history.count() > 0)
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
        keys = {market.key for market in self.view.markets}
        markets = self.view.markets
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
        self.plan_status.setText(
            f"Version {plan.version} · Replay {self._stage(plan)}" if plan else "New plan"
        )

    def _save(self) -> None:
        market = self.market.currentData()
        if market is None:
            self.message.setText("Select a recorded market.")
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

    def _stage(self, plan: TradePlan) -> str:
        report = next(
            (
                r
                for r in self.view.reports
                if (r.plan_id, r.plan_version) == (plan.plan_id, plan.version)
            ),
            None,
        )
        if report is None:
            return "Pending"
        return f"{report.status} · synthetic" if report.synthetic else report.status.value

    def _start(self) -> None:
        window = ReplayWindow(
            *(
                field.dateTime().toSecsSinceEpoch()
                for field in (self.calibration, self.start, self.end)
            )
        )
        criteria = ReplayCriteria(
            _decimal(self.funds),
            self.min_settled.value(),
            _decimal(self.coverage),
            _decimal(self.net_floor),
            _decimal(self.drawdown),
            self.proxies.isChecked(),
        )
        request = ReplayRequest(self.targets.currentData(), window, criteria)
        self.running = self._request("plans_replay_start", request=request)
        if self.running:
            self.progress.setValue(0)
            self.message.setText("Running offline replay…")
        self._controls()

    def _choose_report(self) -> None:
        run_id = self.run_history.currentData()
        if run_id:
            self._request("plans_report", run_id=run_id)

    @Slot(int, str)
    def _progress(self, percent: int, name: str) -> None:
        self.progress.setValue(percent)
        self.message.setText(f"Replaying {name}…")

    def _update_view(self, view: ReplayView, *, show_latest: bool = False) -> None:
        new_data = self.view is None or self.view.dataset_id != view.dataset_id
        self.view = view
        self.observe.set_plans(view)
        self.dataset.setText(
            f"{view.dataset_name}\n{'Synthetic data' if view.synthetic else 'Recorded data'}"
        )
        if new_data:
            start, end = (
                QDateTime.fromSecsSinceEpoch(view.start, UTC),
                QDateTime.fromSecsSinceEpoch(view.end, UTC),
            )
            for field in (self.calibration, self.start, self.end):
                field.setDateTimeRange(start, end)
            self.calibration.setDateTime(start)
            self.start.setDateTime(start.addSecs((view.end - view.start) // 4))
            self.end.setDateTime(end)
        key = view.saved_plan_id or (self.editing.plan_id if self.editing else None)
        with QSignalBlocker(self.plan_table):
            self.plan_table.setRowCount(len(view.plans))
            for row, plan in enumerate(view.plans):
                settings = plan.settings
                for col, value in enumerate(
                    (
                        plan.name,
                        f"{settings.symbol} · {settings.product.title()}",
                        str(plan.version),
                        self._stage(plan),
                    )
                ):
                    self.plan_table.setItem(row, col, QTableWidgetItem(value))
                    self.plan_table.item(row, col).setToolTip(value)
                if plan.plan_id == key:
                    self.plan_table.selectRow(row)
        if new_data or view.saved_plan_id:
            self._edit(next((plan for plan in view.plans if plan.plan_id == key), None))
        elif self.editing:
            self.plan_status.setText(
                f"Version {self.editing.version} · Replay {self._stage(self.editing)}"
            )
        selected = self.targets.currentData()
        self.targets.clear()
        markets = {(market.key, size) for market in view.markets for size in market.timeframes}
        eligible = [
            p for p in view.plans if (p.settings.market_key, p.settings.timeframe) in markets
        ]
        if eligible:
            self.targets.addItem(
                f"All matching plans ({len(eligible)})", tuple(p.plan_id for p in eligible)
            )
        for plan in eligible:
            self.targets.addItem(f"{plan.name} · v{plan.version}", (plan.plan_id,))
        index = self.targets.findData(selected)
        if index >= 0:
            self.targets.setCurrentIndex(index)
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

    def _show_report(self, report: ReplayReport) -> None:
        self.report = report
        self.log_page = 0
        metrics = report.metrics
        evidence = "Synthetic recording" if report.synthetic else "Recorded data"
        stamp = "yyyy-MM-dd HH:mm:ss"
        dates = f"{_utc(report.window.start, stamp)} – {_utc(report.window.end, stamp)} UTC"
        criteria = report.criteria
        self.summary.setText(
            f"{report.status} · {evidence} · {report.dataset_name}\n{report.reason}\n{dates}\n"
            f"Signals {metrics.signals} · Skipped {metrics.skipped} · Settled {metrics.settled} · Unresolved {metrics.unresolved}\n"
            f"Net P/L {metrics.net_pnl} · Drawdown {metrics.drawdown} · Coverage {metrics.coverage:.2f}% · Estimated settlements {metrics.estimated_settlements}"
        )
        self.summary.setToolTip(
            f"Calibration starts {_utc(report.window.calibration_start, stamp)} UTC.\n"
            f"Win {metrics.wins} · Loss {metrics.losses} · Draw {metrics.draws}\n"
            f"Criteria: ≥ {criteria.min_settled} settlements, ≥ {criteria.min_coverage}% coverage, "
            f"net P/L ≥ {criteria.min_net_pnl}, drawdown ≤ {criteria.max_drawdown}."
        )
        self._render_log()

    def _change_log_page(self, delta: int) -> None:
        self.log_page += delta
        self._render_log()
        self._controls()

    def _render_log(self) -> None:
        events = self.report.events
        start = self.log_page * LOG_PAGE_SIZE
        current = events[start : start + LOG_PAGE_SIZE]
        with QSignalBlocker(self.log):
            self.log.clearSelection()
            self.log.setRowCount(len(current))
            for row, event in enumerate(current):
                values = (
                    _utc(event.at, "MM-dd HH:mm:ss"),
                    event.action,
                    event.code,
                    _utc(event.expiry_at, "HH:mm:ss") if event.expiry_at is not None else "—",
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
        elif isinstance(value, ReplayReport):
            self._show_report(value)
        if error:
            self.message.setText(error[1])
        elif operation == "plans_save":
            self.message.setText("Plan saved.")
        elif operation == "plans_replay_done":
            self.message.setText(
                "Replay finished. Select any saved report to inspect its decisions."
            )
        elif operation in ("plans_open", "plans_dataset", "plans_demo"):
            self.message.setText("Choose a plan or add demo plans to try Replay offline.")
        self._controls()
