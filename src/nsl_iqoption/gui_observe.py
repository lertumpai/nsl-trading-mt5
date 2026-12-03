"""Observe controls and the real-time Dashboard decision log."""

from collections import deque
from math import ceil
from time import monotonic, time

from PySide6.QtCore import QSignalBlocker, Signal, Slot
from PySide6.QtWidgets import (
    QComboBox,
    QFrame,
    QHBoxLayout,
    QPlainTextEdit,
    QSpinBox,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .gui_state import DesktopSnapshot
from .gui_widgets import button, card, label, local_time, table
from .models import SessionState
from .observe import ObserveCriteria, ObserveEvent, ObserveView
from .replay import ReplayStatus
from .replay_workspace import ReplayView

REASONS = {
    "OBSERVE_STARTED": "Waiting for close",
    "OBSERVE_PAUSED": "Observation paused",
    "RISK_PASSED": "Risk checks passed",
    "NO_PULLBACK": "No pullback setup",
    "NO_TREND_BREAKOUT": "No breakout",
    "PULLBACK_UNCONFIRMED": "No confirmation yet",
    "PULLBACK_INVALIDATED": "Pullback invalidated",
    "PAYOUT_BELOW_MIN": "Payout below minimum",
    "PURCHASE_WINDOW_CLOSED": "Original cutoff expired",
    "PRICE_STALE": "Price feed stale",
    "WARMING_UP": "Waiting for more bars",
    "CATALOG_STALE": "Market data stale",
}


def _choices(combo: QComboBox, options: list[tuple[str, object]]) -> None:
    current = combo.currentData()
    with QSignalBlocker(combo):
        combo.clear()
        selected = 0
        for index, (text, value) in enumerate(options):
            combo.addItem(text, value)
            if value == current:
                selected = index
        if options:
            combo.setCurrentIndex(selected)


def _cells(widget, row: int, values: tuple) -> None:
    for column, value in enumerate(values):
        widget.setItem(row, column, QTableWidgetItem(str(value)))


class ObserveControls(QWidget):
    started = Signal()

    def __init__(self, worker):
        super().__init__()
        self.worker = worker
        self.pending = False
        self.connected = False
        self.view = ObserveView(None)
        self.plans: ReplayView | None = None
        layout = QVBoxLayout(self)
        group, settings = card()
        settings.addWidget(label("Live evaluation · read-only", "cardTitle"))
        choices = QHBoxLayout()
        self.targets = QComboBox()
        self.targets.setAccessibleName("Plans to observe")
        self.start = button("Start Observe", primary=True)
        self.start.clicked.connect(self._start)
        choices.addWidget(self.targets, 1)
        choices.addWidget(self.start)
        settings.addLayout(choices)
        fields = QHBoxLayout()
        self.minutes = self._field(fields, "Minimum minutes", 15, 1, 1440)
        self.signals = self._field(fields, "Minimum signals", 3, 1, 100_000)
        self.timely = self._field(fields, "Timely signals (%)", 90, 0, 100)
        fields.addStretch()
        settings.addLayout(fields)
        self.status = label(
            "Connect to IQ Option to observe a plan that passed Replay.", "muted", wrap=True
        )
        settings.addWidget(self.status)
        layout.addWidget(group)
        group, runs = card()
        actions = QHBoxLayout()
        actions.addWidget(label("Observe runs", "cardTitle"), 1)
        self.pause = button("Pause selected")
        self.pause.clicked.connect(self._pause)
        self.pause_all = button("Pause all")
        self.pause_all.clicked.connect(lambda: self._request("observe_pause", plan_id=None))
        actions.addWidget(self.pause)
        actions.addWidget(self.pause_all)
        runs.addLayout(actions)
        self.runs = table(["PLAN", "MARKET", "STATE", "SIGNALS", "TIMELY", "SKIPS", "EVIDENCE"])
        self.runs.itemSelectionChanged.connect(self._controls)
        runs.addWidget(self.runs)
        layout.addWidget(group, 1)
        worker.snapshot.connect(self._session)
        worker.observe_updated.connect(self._update)
        worker.completed.connect(self._completed)
        self._controls()

    @staticmethod
    def _field(layout: QHBoxLayout, title: str, value: int, low: int, high: int) -> QSpinBox:
        layout.addWidget(label(title, "formLabel"))
        field = QSpinBox()
        field.setAccessibleName(title)
        field.setRange(low, high)
        field.setValue(value)
        layout.addWidget(field)
        return field

    @Slot(object)
    def _session(self, account: DesktopSnapshot) -> None:
        self.connected = (
            account.state is SessionState.CONNECTED and account.selected_balance() is not None
        )
        self._controls()

    def set_plans(self, plans: ReplayView) -> None:
        self.plans = plans
        self._targets()

    def select_plan(self, plan_id: str) -> None:
        index = next(
            (i for i in range(self.targets.count()) if self.targets.itemData(i) == (plan_id,)), -1
        )
        if index >= 0:
            self.targets.setCurrentIndex(index)

    def _targets(self) -> None:
        active = {run.plan_id for run in self.view.runs if run.ended_at is None}
        own = self.plans
        if own is None:
            return
        passed = {
            (report.plan_id, report.plan_version)
            for report in own.reports
            if report.status is ReplayStatus.PASSED
        }
        ready = [
            plan
            for plan in own.plans
            if (plan.plan_id, plan.version) in passed and plan.plan_id not in active
        ]
        options = (
            [(f"All Replay-passed plans ({len(ready)})", tuple(p.plan_id for p in ready))]
            if ready
            else []
        )
        options.extend((f"{plan.name} · v{plan.version}", (plan.plan_id,)) for plan in ready)
        _choices(self.targets, options)
        self._controls()

    def _start(self) -> None:
        criteria = ObserveCriteria(self.minutes.value(), self.signals.value(), self.timely.value())
        self._request("observe_start", plan_ids=self.targets.currentData(), criteria=criteria)

    def _selected_run(self):
        rows = self.runs.selectionModel().selectedRows()
        return self.view.runs[rows[0].row()] if rows else None

    def _pause(self) -> None:
        run = self._selected_run()
        if run is not None and run.ended_at is None:
            self._request("observe_pause", plan_id=run.plan_id)

    def _request(self, operation: str, **values) -> None:
        self.pending = self.worker.request(operation, **values)
        self._controls()
        if not self.pending:
            self.status.setText("The desktop worker is unavailable.")

    def _controls(self) -> None:
        self.start.setEnabled(self.connected and self.targets.count() > 0 and not self.pending)
        selected = self._selected_run()
        self.pause.setEnabled(
            selected is not None and selected.ended_at is None and not self.pending
        )
        self.pause_all.setEnabled(
            any(run.ended_at is None for run in self.view.runs) and not self.pending
        )

    @Slot(object)
    def _update(self, view: ObserveView) -> None:
        selected = self._selected_run()
        self.view = view
        if view.notice:
            self.status.setText(view.notice)
        now = time()
        with QSignalBlocker(self.runs):
            self.runs.clearSelection()
            self.runs.setRowCount(len(view.runs))
            for row, run in enumerate(view.runs):
                state = "Observing" if run.ended_at is None else run.end_reason or "Paused"
                _cells(
                    self.runs,
                    row,
                    (
                        f"{run.name} · v{run.version}",
                        f"{run.symbol} · {run.product.title()}",
                        state,
                        run.signals,
                        f"{run.timely}/{run.signals}",
                        run.skipped,
                        run.result(now),
                    ),
                )
                elapsed = max(
                    0, (run.ended_at if run.ended_at is not None else now) - run.started_at
                )
                timely = run.timely * 100 / run.signals if run.signals else 0
                self.runs.item(row, 6).setToolTip(
                    f"{elapsed / 60:.1f}/{run.criteria.min_minutes} minutes · "
                    f"{run.signals}/{run.criteria.min_signals} signals · "
                    f"{timely:.1f}% timely (target {run.criteria.min_timely}%) · {run.skipped} skips. "
                    "At least one recorded skip is required as evidence."
                )
                if selected and run.run_id == selected.run_id:
                    self.runs.selectRow(row)
        self._targets()

    @Slot(str, object, object)
    def _completed(self, operation: str, value: object, error: object) -> None:
        if operation not in ("observe_start", "observe_pause"):
            return
        self.pending = False
        if error:
            self.status.setText(error[1])
        elif operation == "observe_start" and value:
            self.started.emit()
        self._controls()


class DecisionLog(QFrame):
    def __init__(self, worker):
        super().__init__()
        self.setObjectName("card")
        self.worker = worker
        self.view = ObserveView(None)
        self.filtered: list[ObserveEvent] = []
        self.selected_id: str | None = None
        self.latencies: deque[float] = deque(maxlen=250)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        header = QHBoxLayout()
        header.addWidget(label("Decision Log", "cardTitle"), 1)
        self.timing = label("", "small")
        header.addWidget(self.timing)
        layout.addLayout(header)
        filters = QHBoxLayout()
        self.pair = QComboBox()
        self.plan = QComboBox()
        self.event_type = QComboBox()
        self.run = QComboBox()
        for widget, name in (
            (self.pair, "Market"),
            (self.plan, "Plan"),
            (self.event_type, "Event"),
            (self.run, "Run"),
        ):
            widget.setAccessibleName(f"Decision Log filter by {name}")
            widget.currentIndexChanged.connect(self._render)
            filters.addWidget(widget, 1)
        _choices(
            self.event_type,
            [
                ("All events", None),
                *((action, action) for action in ("Would enter", "Skip", "Wait", "State")),
            ],
        )
        layout.addLayout(filters)
        self.hint = label("Start Observe from Plans to receive live decisions.", "muted")
        layout.addWidget(self.hint)
        self.log = table(["TIME", "MARKET", "PLAN", "DECISION", "REASON", "PAYOUT", "CUTOFF"])
        self.log.itemSelectionChanged.connect(self._selected)
        layout.addWidget(self.log, 1)
        self.detail = QPlainTextEdit()
        self.detail.setReadOnly(True)
        self.detail.setMaximumHeight(165)
        self.detail.setPlaceholderText(
            "Select a decision to see the signal, risk checks, and source candles."
        )
        layout.addWidget(self.detail)
        self.worker.observe_updated.connect(self.update_view)
        self.worker.completed.connect(self._completed)
        self._set_filters()

    def _set_filters(self) -> None:
        pairs = sorted({(run.symbol, run.product) for run in self.view.runs})
        plans = {run.plan_id: run.name for run in reversed(self.view.runs)}
        _choices(
            self.pair,
            [
                ("All markets", None),
                *(
                    (f"{symbol} · {product.title()}", (symbol, product))
                    for symbol, product in pairs
                ),
            ],
        )
        _choices(self.plan, [("All plans", None), *((name, key) for key, name in plans.items())])
        _choices(
            self.run,
            [
                ("All runs", None),
                *(
                    (
                        f"{run.name} · v{run.version} · {local_time(run.started_at, date=True)}",
                        run.run_id,
                    )
                    for run in self.view.runs
                ),
            ],
        )

    @Slot(object)
    def update_view(self, view: ObserveView) -> None:
        if view.user_id != self.view.user_id:
            self.selected_id = None
            self.latencies.clear()
            self.timing.clear()
        if view.runs != self.view.runs:
            self.view = view
            self._set_filters()
        else:
            self.view = view
        self._render()
        if self.isVisible():
            visible = {event.signal_id for event in self.filtered}
            completed = monotonic()
            self.latencies.extend(
                (completed - received) * 1_000
                for identifier, received in view.samples
                if identifier in visible
            )
        if self.latencies:
            ordered = sorted(self.latencies)
            self.timing.setText(
                f"Candle to UI p95 {ordered[ceil(len(ordered) * 0.95) - 1]:.0f} ms · {len(ordered)} samples"
            )

    def _render(self) -> None:
        runs = {run.run_id: run for run in self.view.runs}
        pair, plan, action, run_id = (
            combo.currentData() for combo in (self.pair, self.plan, self.event_type, self.run)
        )
        self.filtered = [
            e
            for e in self.view.events
            if e.run_id in runs
            and (pair is None or (runs[e.run_id].symbol, runs[e.run_id].product) == pair)
            and (plan is None or runs[e.run_id].plan_id == plan)
            and (action is None or e.action == action)
            and (run_id is None or e.run_id == run_id)
        ]
        self.hint.setText(
            "Showing recent recorded decisions."
            if self.filtered
            else "No matching decisions. Start Observe from Plans to receive live decisions."
        )
        keep = False
        with QSignalBlocker(self.log):
            self.log.clearSelection()
            self.log.setRowCount(len(self.filtered))
            for row, event in enumerate(self.filtered):
                run = runs[event.run_id]
                direction = f" · {event.direction}" if event.direction in ("CALL", "PUT") else ""
                _cells(
                    self.log,
                    row,
                    (
                        local_time(event.time),
                        f"{run.symbol} · {run.product.title()}",
                        f"{run.name} · v{run.version}",
                        event.action + direction,
                        REASONS.get(event.reason, event.reason.replace("_", " ").capitalize()),
                        f"{event.payout}%" if event.payout is not None else "—",
                        local_time(event.cutoff_at) if event.cutoff_at is not None else "—",
                    ),
                )
                self.log.item(row, 4).setToolTip(f"{event.reason}\n{event.detail}")
                if event.signal_id == self.selected_id:
                    self.log.selectRow(row)
                    keep = True
        if not keep:
            self.selected_id = None
            self.detail.clear()

    def _selected(self) -> None:
        rows = self.log.selectionModel().selectedRows()
        if not rows:
            return
        event = self.filtered[rows[0].row()]
        self.selected_id = event.signal_id
        self.detail.setPlainText(self._event_text(event))
        self.worker.request("observe_detail", signal_id=event.signal_id)

    @staticmethod
    def _event_text(event: ObserveEvent) -> str:
        lines = [f"{event.action} · {event.reason}\n{event.detail}", f"Signal ID {event.signal_id}"]
        if event.candle_close is not None:
            lines.append(
                f"Closed at {local_time(event.candle_close, date=True)} · Close to feed {event.feed_delay_ms} ms"
            )
        if event.expiry_at is not None:
            lines.append(
                f"Expiry {local_time(event.expiry_at)} · Cutoff {local_time(event.cutoff_at)}"
            )
        return "\n".join(lines)

    @Slot(str, object, object)
    def _completed(self, operation: str, value: object, error: object) -> None:
        if operation != "observe_detail" or error or not value:
            return
        identifier, evidence = value
        if identifier != self.selected_id:
            return
        event = next((item for item in self.filtered if item.signal_id == identifier), None)
        if event is None:
            return
        lines = [self._event_text(event)]
        if evidence:
            signal = evidence["signal"]
            limits = evidence["plan"]["settings"]["risk"]
            lines.extend(
                [
                    f"{signal['code']} · {signal['detail']}",
                    f"Payout {event.payout if event.payout is not None else 'unknown'} · minimum {limits['minimum_payout']}% · Stake {limits['stake']} · Exposure cap {limits['max_exposure']}",
                ]
            )
            account = evidence["account"]
            if account:
                lines.append(
                    f"Available {account['funds']} · Open {account['open_count']} · Reserved {account['exposure']} · Daily P/L {account['daily_pnl']}"
                )
            for candle in evidence["candles"]:
                lines.append(
                    f"{local_time(candle['end'])} · O {candle['open']}  H {candle['high']}  L {candle['low']}  C {candle['close']}"
                )
        self.detail.setPlainText("\n".join(lines))
